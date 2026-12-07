# Threat model: add-product-ordering

Mode: `threat-model` (post-LLD). Inputs: `proposal.md`, `design.md` (HLD D1–D13 +
LLD §1–§12), `specs/product-ordering/spec.md` (36 scenarios),
`contracts/openapi/product-ordering.yaml` (Redocly-clean, 11 operations),
`contracts/asyncapi/product-ordering.yaml` (AsyncAPI-clean, 4 event types),
`docs/adr/0004-component-identities-stack.md`,
`docs/adr/0009-product-ordering-catalog-consumption.md`, AGENTS.md §7/§8.6
(binding). Precedents: the archived product-catalog threat model (TM-01…T-22
closures) and the CPQ-simulator threat model (TM-CPQ-01…06). The component
reuses `galaxy_common.auth` / `tmf_handler` / `policy.authorize` /
`IdempotencyGateway` / `OutboxWriter` / `HubPublisher` as-is, so those closures
are inherited; this model verifies the inheritance and models what is new (the
TMF622 intake surface, the dual sync+async entry, the state machine, the
cancellation flow, revisions, the `product_spec_usage` writer seam, the
catalog-read trust edge, and the async queue's IAM-only trust note flagged in
design §9 / board m-0265).

Foundation claims verified in code for this model:
`packages/py-common/src/galaxy_common/policy.py` (fail-closed `authorize`:
deny → 403 + audit, VP error → 503 + audit, no retry),
`packages/py-common/src/galaxy_common/idempotency.py` (effective key
`{handler}#{principal}#{hash(resolved_key)}`, principal from the **verified**
caller contextvar), `packages/py-common/src/galaxy_common/observability.py`
(`resolve_correlation_id`: ≤ 64 chars, `[A-Za-z0-9._-]` only, mismatch
discarded + fresh id generated, never echoed),
`packages/py-common/src/galaxy_common/events.py` (`assert_no_secrets` before
every outbox row, fail-closed).

Board: findings TM-PO-01 and TM-PO-02 posted as challenges addressed to
`technical-designer`; the design's flagged async trust note (m-0265 / §9) is
answered here (accepted risk AR-1 with a forward obligation).

**Re-verification (2026-12-06):** both findings fixed by `technical-designer`
in design.md and verified against the files (m-0267/m-0268 answered and
resolved). TM-PO-01: §8 now grants the consumer function
`secretsmanager:GetSecretValue` scoped to
`secret:galaxy/dev/product-ordering/m2m-client-secret*` (same scope as the API
function, rationale stated), and the consumer env drops **only** the
JWT/Cedar/idempotency vars (`GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`,
`GALAXY_AUTH_AUDIENCE`, `GALAXY_VP_POLICY_STORE_ID`,
`IDEMPOTENCY_TABLE_NAME`), retaining `GALAXY_M2M_CLIENT_ID`,
`GALAXY_AUTH_TOKEN_ENDPOINT`, `GALAXY_HUB_PUBLISH_URL`,
`GALAXY_CATALOG_API_URL`; no-VP/no-DynamoDB/no-JWT kept; §9 and §10 updated
consistently. TM-PO-02: §3.4 step 2 now **requires** the `externalId` message
attribute on the async entry — absent → permanent 400-class rejection (logged
+ acked), mismatch → 400 — so every accepted async order carries a natural key
and `UNIQUE(external_id)` is the complete redelivery guard; §3.5 names both
attribute cases as classification test cases; §6 message contract, §11 error
model and §12 unit-test list agree; the contract's info-level async-entry
description matches (schema unchanged — `externalId` stays optional on the
sync entry). Verdict flipped to PASS.

## 1. Assets and data classification

| Asset | Classification | Where it lives | Notes |
|---|---|---|---|
| Product orders (`product_order`, `product_order_item`) | Business-confidential (enterprise customer references: `relatedParty`, `billingAccount`); **no PII, no natural-person data in the walking skeleton** | DSQL (shared cluster, `product_order*` tables); full resource as opaque `order_payload` jsonb (never filtered on) | Integrity-critical downstream: change 5 decomposes from `ProductOrderCreateEvent`; the state machine is the invariant |
| Item relationships, revision links, cancellation records (`product_order_item_relationship`, `product_order_revision`, `product_order_cancellation`) | Business-confidential | DSQL; PONR fact in `ponr_report` jsonb (opaque, never filtered on) | The PONR *fact* storage; decisions belong to change 6 |
| Order-reference registry rows (`product_spec_usage`) | Integrity-critical access-control data (catalog delete guard) | DSQL Foundation cluster; **written by this change** (D10/ADR-0009 direct insert, seam columns only) | Tampering/absence = a referenced spec becomes deletable; product-catalog remains owner + sole reader; parity test pins the write shape |
| Outbox rows (`product_ordering_outbox`) | Publisher-owned operational data | DSQL; py-common `OUTBOX_DDL` shape renamed per m-0027 | Sweeper reads via the `GALAXY_OUTBOX_TABLES` registry (regex-validated, delivered); `assert_no_secrets` before every row |
| M2M client secret (`galaxy/dev/product-ordering/m2m-client-secret`) | Secret | **Secrets Manager only** (written by the ComponentIdentities provisioner, ADR-0003/0004; never CFN state/outputs/logs) | Read at run time by `m2m.py`; IAM `GetSecretValue` scoped to the secret path; one client, two audiences (hub publish + catalog reads) |
| M2M access tokens (hub publish, catalog reads) | Bearer credentials | In-memory per warm environment, 55-min cache | Never stored, never logged, never returned |
| CPQ simulator M2M client (`galaxy-dev-cpq-simulator-m2m`) + secret | Access-control data (integrity-critical) | Delivered ComponentIdentities `SIMULATOR_REGISTRY`; Cedar policy `name/orderIntakeProductOrder` pins its client id | The only machine principal granted `manageProductOrder` besides admins |
| `manageProductOrder` Cedar action + policies (`orderIntakeProductOrder`, `productOrderingPublishBinding`) | Security configuration | Existing `GalaxyIdentity` policy store; additive `CfnPolicy` ×2 with deploy-time client-id tokens interpolated by CDK | Default-deny store; cross-kind confusion default-denied |
| Platform idempotency records | Operational | DynamoDB `galaxy-idempotency` (shared) | Principal-scoped effective keys (ICA TM-01 binding inherited) |
| Order lifecycle events (4 types; create event carries the **full** order resource) | Business-confidential | Envelope → hub boundary → bus → listener queues | `assert_no_secrets` publisher-side + hub-boundary re-check (delivered); payload = TMF resource shape only |
| SQS intake queue + DLQ | Operational; **IAM-only channel** (no caller token on messages) | `galaxy-dev-product-ordering-intake` + DLQ, `maxReceiveCount` 5 | The queue policy (SendMessage from the CPQ simulator role only) is the async entry's authorization boundary — see AR-1 |

No durable executions in this change, so "secrets in step results" is N/A;
secrets in logs are covered by Powertools redaction + `assert_no_secrets`
(outbox path, re-checked at the hub boundary) + the provisioner's delivered
`secrets_guard`.

## 2. Trust boundaries and entry points

| Boundary / entry point | Exposure | Controls |
|---|---|---|
| Internet → `galaxy-dev-product-ordering` HTTP API (`/tmf-api/productOrderingManagement/v5`) | Public | **Handler-side** JWT auth (`tmf_handler(auth=AuthConfig(...))`, required-by-default — ICA TM-02 closure inherited); audience = PKCE web client + the CPQ simulator M2M client id; stage throttle 100 rps / 50 burst; TMF-shaped 401/403/503 |
| Caller → command routes (create, cancel, revision, hold/unhold, status report, item relationships, PATCH) | Public | Fail-closed Cedar `manageProductOrder` per command (CPQ simulator client pinned by client id; admin via the delivered blanket permit); deny → 403 + audit; VP unavailable → 503 + audit |
| Caller → read routes (list/get, relationship list, cancellation get) | Public | Auth-only by design (D12 — no scoping dimension exists yet; same posture as catalog D8) — see AR-2 |
| CPQ simulator role → SQS intake queue (`SendMessage`) | AWS-internal, **IAM-only** | Scoped cross-stack grant: `sqs:SendMessage` on the intake queue **only**, never a wildcard (stub T-5 pattern); messages carry no caller token → the queue policy is the async entry's authorization boundary (AR-1) |
| Consumer Lambda → DSQL / product-catalog API / hub publish boundary / Secrets Manager / Cognito token endpoint | AWS-internal | Same accept module as sync: catalog reads with the dedicated M2M token (ADR-0009), post-commit hub publish, `assert_no_secrets` on outbox rows; least-privilege IAM per function (design §8 — TM-PO-01 **resolved**: the consumer now carries `secretsmanager:GetSecretValue` scoped to the secret path, same scope as the API function) |
| Lambda → Cognito JWKS / Verified Permissions / Secrets Manager / DSQL / DynamoDB | AWS-internal | Least-privilege IAM per function (design §8: DSQL connect, `IsAuthorized` on the policy-store ARN, `GetSecretValue` scoped to the secret path, all five idempotency verbs on the API function — the m-0015 lesson); `cdk-nag` clean |
| Hub sweeper → `product_ordering_outbox` | AWS-internal (scheduled) | Delivered sweeper; table name regex-validated before interpolation; registry entry added additively |
| Custom resource (migrations) | CFN-invoked | Idempotent via the `schema_migrations` ledger; IAM: DSQL connect only |
| Future: `order-intake` agent / MCP tools via AgentCore Gateway | — (seam only) | The OpenAPI contract doubles as the tool surface; agent writes must go through the same Cedar-gated API, never direct DB access (AGENTS.md §2.5) — forward obligation recorded (T-13) |

Not applicable to this change: inbound callback/webhook endpoints (**none** —
status reports are synchronous REST commands, D6; no HMAC/OAuth callback
surface); outbound calls to caller-supplied URLs (**no SSRF surface** — the only
outbound calls are the fixed catalog and hub URLs from stack config); agents/MCP
tools and prompt injection (none — seam noted); UIs and `localStorage` (no
frontend); durable executions (none).

## 3. STRIDE table

| # | Threat | Element | S/T/R/I/D/E | Likelihood / Impact | Required mitigation | Design covers? |
|---|---|---|---|---|---|---|
| T-1 | Forged/tampered token accepted on the HTTP API | `galaxy_common.auth` (reused) | S | Low / High | RS256 pinning, `iss`, `exp`/`nbf`/`iat`, `token_use=access`, audience via `aud`-or-`client_id`, deterministic principal-kind rule (`sub == client_id` ⇒ Client) — all closed in ICA TM-01 and inherited as-is (verified in `auth.py`) | Yes (delivered helper) |
| T-2 | Wrong principal kind on a command route (user token as Client, or M2M token as User) | Cedar policies + `galaxy_common.auth` | E | Low / Medium | `orderIntakeProductOrder` names exactly one Client principal (the CPQ simulator client id); the delivered `adminFullAccess` requires `principal is User`; kind rule is deterministic; cross-kind confusion default-denied (design §9) | Yes (D12; policy text §5) — build-verify with real Cedar |
| T-3 | M2M client publishes events impersonating another component (`source: urn:galaxy:<other>`) | Hub boundary + Cedar | S | Low / High | ADR-0003/0004 dedicated client pinned by `name/productOrderingPublishBinding` to `sourceComponent == "product-ordering"`; the hub boundary validates the binding (delivered D10/TM-01); client id joins the hub audience automatically via ComponentIdentities | Yes (D11/ADR-0004) — build-verify with real Cedar (m-0015 lesson) |
| T-4 | Anonymous endpoint via forgotten auth wiring | `tmf_handler` wiring | E | Low / High | Auth required-by-default at handler construction (ICA TM-02 closure, delivered); all 11 routes use `auth=AuthConfig(...)`; the router answers unknown routes with TMF 404 | Yes (inherited; design §5 route table) |
| T-5 | **Mass assignment via merge-patch** — `state`, `id`, `externalId`, `creationDate` or unknown keys applied | PATCH handler + contract | T | Low / Medium | Closed patchable allowlist `{description, category, priority, requestedStartDate, requestedCompletionDate, place, relatedParty, billingAccount}`; `state` is **never** patchable (hold/unhold are dedicated actions, m-0264); any other key → 400 naming the key; state-guard: patch accepted only in `acknowledged`/`inProgress` (final, held, pending and cancellation states → 409); `additionalProperties: false` on the contract makes Schemathesis exercise it | Yes (§1/§3.2, m-0264; contract closed) |
| T-6 | Mass assignment via create payload (`state`, `id`, `href` injected at acceptance) | Create handler + contract | T | Low / Medium | Closed create payload (`additionalProperties: false`) against the explicit field list + optional `@type`; `state`/`id`/`href`/`creationDate` → 400 naming the key; orders always start `acknowledged` by construction | Yes (§1/§3.4; contract closed) |
| T-7 | SQL injection via `state` filter, `fields=`, paging params, or `{id}` path | `repository.py` | T | Low / High | Parameterized SQL only (AGENTS.md §8.4); `fields=` is an allow-list applied as a post-query projection (unknown attribute → 400), never interpolated into SQL text; `{id}` is a UUID path param; `state` filter is a typed column with a parameterized `IN`/`=` | Yes (design › Security; §2) — build-verify that `fields=` never reaches SQL text |
| T-8 | SSRF via any caller-supplied URL | Outbound path | S | Low / High | **No caller-supplied URL is ever fetched**: the only outbound calls are the fixed catalog (`GALAXY_CATALOG_API_URL`) and hub (`GALAXY_HUB_PUBLISH_URL`) URLs from stack config; JWKS/VP/Secrets/token endpoints are fixed config, never request-derived | Yes (HLD Security; §9) |
| T-9 | Secrets riding an event or an outbox row | `OutboxWriter`, `HubPublisher`, hub boundary | I | Low / High | `assert_no_secrets` runs before every outbox row is written (py-common, fail-closed — verified) **and is re-run at the hub boundary** (delivered rule 6); rejection never echoes the value; Powertools redaction on logs | Yes (design › Security; delivered) |
| T-10 | M2M secret leaks via CFN state, logs, outputs or responses | ComponentIdentities provisioner (delivered), `m2m.py` | I/D | Low / High | Delivered asset reused: secret written straight to Secrets Manager, only the client id returned to CFN; `secrets_guard` on the provisioner's log/response paths; `m2m.py` caches the **token** (never the secret), never logs/returns it; stack outputs are `ApiEndpoint` + queue URL/ARN only | Yes (delivered asset; design §7/§8) |
| T-11 | Policy-service outage converts to allow | `galaxy_common.policy` (reused) | R | Low / High | Fail closed: one VP call, no retry; timeout/error → 503 `PolicyServiceUnavailable` + `failed` audit; deny → 403 + `denied` audit; audit-write failure propagates as a contained 500 — the request stays denied (ICA TM-05 closure; verified in `policy.py`) | Yes (verified in code) |
| T-12 | Cross-tenant idempotency replay (caller B replays caller A's key) | `IdempotencyGateway` (reused) | S/R | Low / Medium | Effective key `{handler}#{principal}#{hash(resolved_key)}` with the principal from **verified** claims (contextvar set inside `tmf_handler`; verified in `idempotency.py`); failed commands do not consume their key — the spec's 503-then-retry scenario holds | Yes (verified in code) |
| T-13 | Prompt injection / agent tool overreach via the future MCP seam | Seam (no agents in this change) | S | N/A now | No agents/MCP tools in this change. Forward obligation: the contract doubles as the future `order-intake` agent's tool surface; order payloads (caller-supplied text: description, category, characteristics, `relatedParty` names) and event payloads must be treated as **untrusted tool output**; agent writes go through the same Cedar-gated API, never direct DB access (AGENTS.md §2.5) | Yes (seam recorded; forward obligation) |
| T-14 | Event forgery / double-publish / lost event | Outbox + sweeper + hub | T/D | Low / Medium | Events reach the bus only through the hub boundary with the bound M2M client; outbox row written in the same transaction as the state change; publication is at-least-once with consumer dedupe on `data.eventId` (== envelope `id` == row id); conditional `UPDATE … WHERE published_at IS NULL` makes publisher/sweeper races effect-free; rejected transitions write nothing (409 path) | Yes (D11/§7; delivered hub) |
| T-15 | Duplicate order creation (sync retry, async redelivery, concurrent both entries) | Accept handler + DSQL | D/T | Medium / Medium | Two-layer guard (D3): principal-scoped `Idempotency-Key` gateway (sync) + `UNIQUE(external_id)` natural-key constraint (cross-entry, cross-principal); unique violation → rollback, load original, return 201-shaped result; failed commands do not consume their key; OCC exhaustion → 503, never a silent double-write. The keyless-async residual is closed: the `externalId` message attribute is required on the async entry (TM-PO-02 resolved), so every accepted async order carries a natural key | Yes (D3/§2/§3.4/§3.5) |
| T-16 | State-machine bypass (transition from a final state, report while held, patch outside allowed states) | Domain layer | T | Low / Medium | One `ALLOWED_TRANSITIONS` map over the full 11-state set; every mutation goes through it; disallowed → 409, state unchanged, **no event**; the order is re-loaded inside the transaction and re-validated against the fresh state on OCC retry, so a lost race becomes a clean 409, never a double event | Yes (D5/§3.1/§2) |
| T-17 | **Async queue abuse** — a principal with `sqs:SendMessage` submits orders as any `externalId` without a caller token or Cedar check | SQS intake queue + consumer | S/E | Low / Medium | The queue policy is the control: `SendMessage` granted **only** to the CPQ simulator's execution role (scoped cross-stack grant, never a wildcard). The same role's M2M client already holds `manageProductOrder` on the sync path, so the async path grants no privilege the sync path lacks — it skips the Cedar check for one known sender. **Accepted for the showcase with a forward obligation** (AR-1) | Yes (design §9 trust note; m-0265) — evaluated and accepted here |
| T-18 | Catalog outage / misconfiguration converts to silent acceptance or data loss | Catalog client (§4) | R/D | Low / High | Validation runs **before any write** (all-or-nothing); unreachable/5xx/timeout/**own-token errors (401/403)** → 503 `CatalogUnavailable`, nothing stored, key not consumed; catalog 404 → 400 (version does not exist), not an outage; no in-path retries (layered retry ownership); negative results never cached | Yes (D4/§4) |
| T-19 | Cross-component write to `product_spec_usage` corrupts the catalog's delete guard | Acceptance transaction (D10/ADR-0009) | T | Low / Medium | Direct insert inside the acceptance DSQL transaction (atomic — no window where an order exists unregistered); seam columns only (`consumer_component='product-ordering'`, `external_ref`=order id); product-ordering never reads or deletes; parity unit test pins the write shape; a catalog schema change breaks this writer loudly (constraint violation), never silently | Yes (D10/ADR-0009) |
| T-20 | DoS / flood (unauthenticated traffic, oversized payloads, deep paging, queue flood) | HTTP API + queue | D | Low / Low | Stage throttle 100 rps / 50 burst; `limit`/`offset` bounded; hub boundary bounds the envelope (≤250 KB, delivered); queue batch 10 + DLQ caps redelivery; showcase volumes (≤1,000 orders, ≤100 events/day) | Yes (design NFRs; recorded) |
| T-21 | Unbounded `X-Correlation-Id` / `Idempotency-Key` bloats logs and events | Request boundary | D | Low / Low | `resolve_correlation_id` bounds the id (≤ 64 chars, `[A-Za-z0-9._-]` only) and **substitutes** a fresh id on mismatch — never echoed, never logged raw (verified in `observability.py`); the idempotency gateway hashes the key (no bound needed); the contract deliberately declares no `maxLength` (m-0139 lesson) because the delivered helper substitutes | Yes (verified in code) |
| T-22 | Role revocation/demotion not effective until token expiry | `cognito:groups` claim | E | Medium / Medium | Bounded by the 60-min access-token lifetime (ICA TM-03 closure inherited) | Yes (inherited, recorded) |
| T-23 | Orphaned M2M client + secret after teardown | Cognito client, Secrets Manager | I | Low / Low | Provisioner Delete is a no-op by design (ADR-0004); the teardown runbook removes client + secret explicitly (design › Migration Plan step 7) | Yes (recorded) |
| T-24 | Real-IAM gaps invisible to moto-based contract tests | Deploy smoke | — | Medium / Medium | Board m-0015 lesson: the design mandates ≥1 **real-AWS** command check before "done" (smoke list, design §8); the grant list copies the identity stack's five idempotency verbs verbatim; the consumer's grant list is corrected (TM-PO-01 resolved — scoped `GetSecretValue` present), so the async legs pass on real AWS | Yes (design §8, corrected) |

## 4. Galaxy-specific checks

- **SSRF via registry URLs:** N/A and pass — the component makes **no outbound
  calls to caller-supplied input**. The only outbound HTTP is the fixed catalog
  URL (`GALAXY_CATALOG_API_URL`) and hub publish URL (`GALAXY_HUB_PUBLISH_URL`)
  from stack config, plus JWKS/VP/Secrets Manager/token-endpoint calls that are
  all fixed config. No registry URLs exist in this change (integration-hub
  registration of CPQ is change 7). Pass.
- **Callback spoofing:** N/A — **no inbound callback endpoints** in this change
  (status reports are synchronous REST commands with JWT + Cedar, D6; no
  callback-correlation table exists, design §2). The only inbound machine
  credential is the M2M token at the hub boundary (delivered, bound per
  ADR-0003). Pass.
- **IDOR:** covered by accepted risk AR-2 — reads are auth-only (D12, spec:
  "Reading orders requires a valid access token"); any valid pool token,
  including a customer PM's, reads any order including its enterprise customer
  references. No customer/PM scoping dimension exists yet (same posture as
  catalog D8); the `authorize()` seam already carries
  `targetCustomer`/`assignedCustomers` context for change 9's portal scoping.
  Pass with the recorded scope.
- **Prompt injection / agent tool overreach:** N/A — no agents or MCP tools in
  this change. Seam recorded (T-13): the contract is kept strictly
  TMF622/TMF630-conformant (Galaxy extensions clearly marked) so it doubles as
  the future AgentCore Gateway tool schema; when the `order-intake` agent
  lands, order payloads and event payloads are untrusted tool output, and its
  writes must traverse the same Cedar-gated API.
- **Secrets in step results, logs or events:** no durable steps in this change.
  Events: `assert_no_secrets` runs publisher-side before every outbox row
  **and is re-run at the hub boundary** (delivered rule 6) — a direct
  `POST /publish` caller cannot bypass it; rejection never echoes the value.
  Logs: Powertools redaction inherited; the provisioner's `secrets_guard`
  covers the custom-resource paths (delivered, tested). The M2M secret is read
  at run time, cached as a token (never the secret), and never logged, cached
  or returned. Note: `ProductOrderCreateEvent` carries the **full** order
  resource (business-confidential customer references) — accepted
  classification (AR-6), TMF resource shape only, no secrets by rule. Pass.
- **Mass assignment in TMF PATCH:** closed — explicit patchable allowlist
  `{description, category, priority, requestedStartDate,
  requestedCompletionDate, place, relatedParty, billingAccount}`; `state` is
  never patchable (hold/unhold are dedicated actions); any other key → 400
  naming the key; state-guard restricts patching to `acknowledged`/`inProgress`
  (m-0264); `additionalProperties: false` on the contract. The create payload
  is closed the same way. Pass.
- **DLQ replay safety (idempotency):** covered — publication
  is at-least-once by design; consumers dedupe on `data.eventId`; the sweeper's
  conditional `published_at` update makes publisher/sweeper races effect-free;
  the async entry's dedupe is `UNIQUE(external_id)` (redelivered message
  resolves to the original order by construction); the sync entry's is the
  principal-scoped gateway. The former residual (an async message with no
  `externalId` has no dedupe on redelivery) is **closed by TM-PO-02's fix**:
  the `externalId` message attribute is required on the async entry — absent →
  permanent 400-class rejection (logged + acked), mismatch → 400 — so every
  accepted async order carries a natural key (design §3.4 step 2, §3.5
  classification cases, §6, §11, §12; contract info description). Pass.
- **Fail-closed authz (verified in code):** `packages/py-common/.../policy.py`
  — deny → 403 + `denied` audit; VP timeout/error → 503 + `failed` audit, no
  retry; an audit-write failure propagates as a contained 500 and the request
  stays denied. The stack never sets `GALAXY_POLICY_FORCE_FAIL` (design §8).
  Holds.
- **Least-privilege IAM:** per-function grants (design §8): API function —
  DSQL connect, `IsAuthorized` on the policy-store ARN, `GetSecretValue` scoped
  to the secret path, five idempotency verbs, no SQS; consumer — SQS
  Receive/Delete on the intake queue + DLQ only, `GetSecretValue` scoped to the
  secret path (TM-PO-01 fix), no VP, no DynamoDB; migration —
  DSQL connect only; CPQ simulator role — `sqs:SendMessage` on the intake queue
  only (never a wildcard). The former defect (consumer omitting the Secrets
  Manager read the shared accept module requires) is **resolved**: design §8
  now grants the consumer `secretsmanager:GetSecretValue` scoped to
  `secret:galaxy/dev/product-ordering/m2m-client-secret*`, the same scope as
  the API function, and the consumer env retains the M2M/token/hub/catalog vars
  while dropping only the JWT/Cedar/idempotency vars. `cdk-nag` clean is a
  build-stage verification item.

## 5. Findings

| Id | Severity | Area | Owner | Detail and fix guidance |
|---|---|---|---|---|
| TM-PO-01 | **major** | Consumer function IAM grants contradict the shared accept module | technical-designer | **RESOLVED (verified 2026-12-06).** Original finding: design §6 made the consumer run **the same `accept.py` module** as the sync entry (§3.4), which performs (a) catalog validation via `catalog_client.py` — an M2M token from `m2m.py`, which reads `galaxy/dev/product-ordering/m2m-client-secret` from Secrets Manager — and (b) post-commit `HubPublisher.publish` of `ProductOrderCreateEvent` (Flow 2 shows this explicitly), using the same M2M token. But §8's IAM grant list for the consumer function said "**no Secrets Manager**" (and the env list said "same env minus the auth vars" without confirming the M2M/token-endpoint/hub/catalog vars survive). Built as written, the consumer fails closed on `GetSecretValue` for **every** message → 503 → redelivery → DLQ: the spec-required async entry ("Orders are accepted over sync and async entry") cannot accept a single order, and the smoke list's async legs fail on real AWS. This is an internal inconsistency in the design, not a privilege question — the consumer genuinely needs the secret read. **Fix applied (verified in design.md):** (1) §8 grants the consumer `secretsmanager:GetSecretValue` scoped to `secret:galaxy/dev/product-ordering/m2m-client-secret*` — the same scope as the API function — with the rationale stated; (2) §8's construct table states the consumer env drops **only** the JWT/Cedar/idempotency vars (`GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE`, `GALAXY_VP_POLICY_STORE_ID`, `IDEMPOTENCY_TABLE_NAME`) and retains `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT`, `GALAXY_HUB_PUBLISH_URL`, `GALAXY_CATALOG_API_URL`; (3) no-VP/no-DynamoDB/no-JWT kept; §9 (secret read by both functions, scoped grant) and §10 (`GALAXY_VP_POLICY_STORE_ID` marked API-function-only) updated consistently. Board: m-0267 answered (m-0271) and resolved. |
| TM-PO-02 | minor | Async redelivery can duplicate keyless orders | technical-designer | **RESOLVED (verified 2026-12-06).** Original finding: the async entry skips the `IdempotencyGateway` (no caller principal) and relies solely on `UNIQUE(external_id)` (D3/§6), but `externalId` is **optional** in `ProductOrderCreate` and `external_id` is nullable with `UNIQUE` allowing multiple NULLs — a redelivered message whose order carries no `externalId` creates a second order. **Fix applied (verified in design.md + contract):** the require-the-attribute option was chosen — §3.4 step 2 now **requires** the `externalId` message attribute on the async entry: absent → permanent 400-class rejection (logged + acked, never redelivered), present-but-mismatching → 400; every accepted async order therefore carries a natural key, so `UNIQUE(external_id)` is the complete redelivery guard on that path. §3.5 names both attribute cases (missing attribute; attribute/body mismatch) as classification test cases alongside the transient 503/OCC and unexpected-500 cases; §6 message contract, §11 error-model 400 row and §12 unit-test list agree; `contracts/openapi/product-ordering.yaml` info-level async-entry description updated to match (description-only — `ProductOrderCreate` schema unchanged, `externalId` stays optional on the sync entry). Board: m-0268 answered (m-0272) and resolved. |

### Accepted risks (recorded, no action)

- **AR-1 — the async queue is the authorization boundary (the trust note
  flagged in design §9 / m-0265), evaluated and accepted.** The SQS intake
  queue accepts `SendMessage` only from the CPQ simulator's execution role via
  a scoped cross-stack grant (never a wildcard); messages carry no caller
  token, so the consumer runs no JWT/Cedar step. Assessment: this grants **no
  privilege the sync path lacks** — the same role's M2M client is the one
  machine principal pinned to `manageProductOrder` — it merely skips the Cedar
  check for that single known sender, and a compromised simulator role could
  submit orders over the sync path anyway with its own credential. The
  alternative (carrying a caller token in the message) would require the
  simulator to mint per-message tokens for no current gain. **Accepted for the
  showcase; the queue policy is the control.** *Forward obligation:* when
  change 7 registers CPQ as an external system through the integration hub,
  this trust model must be revisited — if the queue's sender scope widens
  beyond the simulator role, the async channel must carry caller identity (or
  the grant must be re-scoped) before any new principal can send.
- **AR-2 — reads are auth-only (D12):** any valid pool token — including a
  customer PM's — reads any order, including enterprise customer references
  (`relatedParty`, `billingAccount`). Spec'd behavior ("Reading orders requires
  a valid access token") and the same posture as catalog D8; no scoping
  dimension exists yet. The `authorize()` seam already carries
  `targetCustomer`/`assignedCustomers` context, so change 9's portal scoping is
  a policy addition, not a redesign. Revisit when the Project Portal lands.
- **AR-3 — DSQL `admin` role (ICA-12):** every function connects as `admin`;
  DB-level least privilege is not available in the delivered cluster pattern —
  inherited platform posture.
- **AR-4 — M2M secret rotation:** none (ICA TM-06 inheritance); teardown
  runbook removes client + secret explicitly (design › Migration Plan step 7).
- **AR-5 — token revocation / role-removal window ≤ 60 min** (inherited
  platform posture, ICA TM-03).
- **AR-6 — `ProductOrderCreateEvent` carries the full order resource**
  (business-confidential customer references) to every registered listener's
  queue. Accepted: the payload is the TMF resource shape only (no secrets by
  rule; `assert_no_secrets` on both sides), and change 5's decomposition needs
  it without a read-back hop (m-0265). Listeners are hub-registered internal
  components.
- **AR-7 — no audit of successful mutations** (inherited posture): deny/failed
  are audited; successful changes are traceable via the event stream,
  `updatedAt` and correlation-id logs. A per-mutation audit table is a later
  hardening item.
- **Pattern-based redaction** inherited from py-common is not exhaustive.
- **Event-hub fixes pending redeploy** (m-0044/m-0045/m-0046): the demo's
  "listener receives the event" leg is blocked on the `Galaxy-dev-EventHub`
  redeploy (Migration Plan step 0); this change's own legs (outbox row written
  in the same transaction, publish attempted, sweeper recovery) are provable
  regardless. Not a security defect — recorded for sequencing.

## 6. Verdict

**PASS.** Both findings are resolved and verified against the updated
design.md and contract (2026-12-06 re-verification):

- **TM-PO-01 (major, was owner `technical-designer`) — RESOLVED.** Design §8
  now grants the consumer function `secretsmanager:GetSecretValue` scoped to
  `secret:galaxy/dev/product-ordering/m2m-client-secret*` (the same scope as
  the API function, rationale stated), and the consumer env drops only the
  JWT/Cedar/idempotency vars while retaining `GALAXY_M2M_CLIENT_ID`,
  `GALAXY_AUTH_TOKEN_ENDPOINT`, `GALAXY_HUB_PUBLISH_URL` and
  `GALAXY_CATALOG_API_URL`; no-VP/no-DynamoDB/no-JWT kept. The shared accept
  module's secret read now works on the queue path, so the spec's async entry
  can accept orders as designed.
- **TM-PO-02 (minor, was owner `technical-designer`) — RESOLVED.** The
  `externalId` message attribute is required on the async entry: absent →
  permanent 400-class rejection (logged + acked), mismatch → 400; both cases
  are named as §3.5 classification test cases; §6/§11/§12 and the contract's
  async-entry description agree. `UNIQUE(external_id)` is now the complete
  redelivery guard on the queue path.

Everything else AGENTS.md §8.6 requires for this change is present and verified:
authn on every route (T-1/T-4); fail-closed Cedar authz on every command,
verified in `policy.py` (T-2/T-11); no SSRF surface (T-8); no callback surface
(N/A); mass assignment closed on both create and PATCH (T-5/T-6); secrets
confined to Secrets Manager with `assert_no_secrets` on both event sides
(T-9/T-10); parameterized SQL only (T-7); two-layer idempotency with the
cross-entry natural-key guard, complete on both entries (T-12/T-15); the
flagged async trust note evaluated and accepted with a forward obligation
(T-17/AR-1). Build-stage verification items for code review: real-Cedar checks
(simulator client accepted; non-intake caller 403; publisher claiming another
source component 403), `cdk-nag` clean on the new stack, the consumer's
corrected grants exercised by the async smoke legs on real AWS (m-0015
lesson), and the TM-PO-02 classification tests (missing attribute and
mismatch → permanent 400-class; 503/OCC and unexpected 500 → transient).

```handoff
status: CHANGES_REQUESTED
change: add-product-ordering
stage: threat-model
agent: security-reviewer
summary: STRIDE-threat-modeled the TMF622 intake design (dual sync+async entry, state machine, cancellation, revisions, catalog-validation edge, outbox events) against the delivered foundation, verifying the inherited closures in code (fail-closed Cedar, principal-scoped idempotency, bounded correlation-id substitution, assert_no_secrets on the outbox path). One major finding: the consumer function's IAM grant list omits the Secrets Manager read the shared accept module requires for catalog validation and hub publishing, so the spec's async entry cannot accept any order as designed (TM-PO-01, owner technical-designer). One minor: async redelivery can duplicate orders that carry no externalId (TM-PO-02). The design's flagged async-queue trust note (m-0265) is evaluated and accepted as risk AR-1 with a forward obligation for change 7.
artifacts:
  - openspec/changes/add-product-ordering/factory/threat-model.md
issues:
  - id: tm-1
    severity: major
    owner: technical-designer
    detail: design.md §8 (IAM grants) says the consumer function has "no Secrets Manager", but §6/§3.4/Flow 2 run the same accept.py on the queue path, which reads the M2M secret from Secrets Manager for catalog validation (catalog_client.py/m2m.py) and post-commit HubPublisher.publish. As written every async message fails closed (503 -> DLQ). Fix: add secretsmanager:GetSecretValue scoped to secret:galaxy/dev/product-ordering/m2m-client-secret* to the consumer grants; state that the consumer env retains GALAXY_M2M_CLIENT_ID, GALAXY_AUTH_TOKEN_ENDPOINT, GALAXY_HUB_PUBLISH_URL, GALAXY_CATALOG_API_URL (only JWT/Cedar/idempotency vars dropped); keep no-VP/no-DynamoDB. Full guidance in threat-model.md §5 TM-PO-01; board challenge posted.
  - id: tm-2
    severity: minor
    owner: technical-designer
    detail: design.md §3.4/§6 + contracts/openapi/product-ordering.yaml: externalId is optional in ProductOrderCreate and the async entry skips the IdempotencyGateway, relying solely on UNIQUE(external_id) — a redelivered message whose order carries no externalId creates a duplicate order. Fix: require the externalId message attribute on the async entry (absent -> permanent 400-class rejection, logged + acked), or explicitly accept the risk; add the case to the §3.5 classification tests. Full guidance in threat-model.md §5 TM-PO-02; board challenge posted.
questions:
next: technical-designer
```
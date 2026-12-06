# Threat model: add-product-catalog

Mode: `threat-model` (post-LLD). Inputs: `proposal.md`, `design.md` (HLD + LLD,
D1–D10 + §1–§7 detailed design), `specs/product-catalog/spec.md` (27 scenarios),
`contracts/openapi/product-catalog.yaml`, `contracts/asyncapi/product-catalog.yaml`,
`docs/adr/0003-per-component-m2m-publisher-identity.md`, AGENTS.md §2.5/§7/§8.6
(binding). Reference patterns: the delivered identity-access threat model
(archive `2026-12-04-add-identity-access`, TM-01…TM-08 closures) and the
event-hub threat model (archive `2026-12-05-add-event-hub`, TM-01…TM-08
closures). The catalog reuses `galaxy_common.auth` / `tmf_handler` /
`policy.authorize` / `IdempotencyGateway` / `OutboxWriter` / `HubPublisher` as-is,
so those closures are inherited; this model verifies the inheritance and models
what is new (the TMF620 surface, the state machine, versioning, the delete guard,
the dedicated M2M publisher identity).

Board: challenge **m-0056** posted against `design.md` §3.5 / the OpenAPI
contract (merge-patch allowlist — finding TM-01 below).

## 1. Assets and data classification

| Asset | Classification | Where it lives | Notes |
|---|---|---|---|
| Product specification versions (`product_specification`) | Internal business data; **no PII, no secrets by rule** | DSQL (shared cluster, `product_`-prefixed tables) | Author-supplied content (name, description, characteristics, links); internal-facing, non-sensitive per the design — but see TM-16 (external PM users share the pool and may read it) |
| Characteristic definitions + constraints (`product_characteristic`) | Internal business data | DSQL; constraints in jsonb (never filtered on) | Change 4 validates order values against them — integrity matters downstream |
| Service-spec links (`product_service_link`) | Internal references | DSQL; `href` stored **inert** (never fetched) | Existence checking is change 2's obligation |
| Order-reference registry (`product_spec_usage`) | Integrity-critical access-control data (delete guard) | DSQL; **no writer until change 4** | Tampering/absence = a referenced spec becomes deletable; FK to `product_specification` is a DB-level backstop |
| Outbox rows (`product_catalog_outbox`) | Publisher-owned operational data | DSQL; py-common `OUTBOX_DDL` shape, renamed per D9/m-0027 | Sweeper reads via the `GALAXY_OUTBOX_TABLES` registry (regex-validated, delivered) |
| M2M client secret (`galaxy/dev/product-catalog/m2m-client-secret`) | Secret | **Secrets Manager only** (written by the provisioner custom resource; never CFN state/outputs/logs) | ADR-0003; read at run time by `m2m.py`; IAM `GetSecretValue` scoped to the path |
| Access/refresh tokens | Bearer credentials | Client-side; short-lived (60 min) | Inherited from identity-access; no revocation until expiry |
| `catalogManager` role + Cognito group | Access-control data (integrity-critical) | DSQL `identity_role` (seeded, `is_system=true`) + Cognito group; Cedar policy | Additive seed; the delivered `eventOperator` pattern |
| Cedar policies (`manageProductSpecification`, publish binding) | Security configuration | Existing `GalaxyIdentity` policy store; additive `CfnPolicy` | Default-deny store |
| Platform idempotency records | Operational | DynamoDB `galaxy-idempotency` (shared) | Principal-scoped effective keys (ICA TM-01 binding inherited) |
| Lifecycle events (`ProductSpecificationStateChangeEvent`) | Internal business data | Envelope → bus → listener queues | `assert_no_secrets` publisher-side + hub-boundary re-check (delivered); payload = id/name/version/familyName/lifecycleStatus only |

No durable executions in this change, so "secrets in step results" is N/A;
secrets in logs are covered by Powertools redaction + `assert_no_secrets`
(outbox path) + the provisioner's `secrets_guard` (delivered asset).

## 2. Trust boundaries and entry points

| Boundary / entry point | Exposure | Controls |
|---|---|---|
| Internet → `galaxy-dev-product-catalog` HTTP API (`/tmf-api/productCatalogManagement/v5`) | Public | **Handler-side** JWT auth (`tmf_handler(auth=AuthConfig(...))`, required-by-default — ICA TM-02 closure inherited); stage throttle 100 rps / 50 burst; TMF-shaped 401/403/503 |
| Caller → mutation routes (create/PATCH/DELETE/serviceLink) | Public | Fail-closed Cedar `manageProductSpecification` per mutation (`principal is User` + `catalogManager`; admin via the delivered blanket permit, which also requires `principal is User`); deny → 403 + audit; VP unavailable → 503 + audit |
| Caller → read routes (list/get) | Public | Auth-only by design (D8 — no scoping dimension); any valid pool token reads the global catalog (recorded, TM-16) |
| Lambda → hub publish boundary (`POST /tmf-api/event/v4/publish`) | AWS-internal HTTPS | Dedicated M2M client (ADR-0003), secret only in Secrets Manager; hub boundary validates the envelope and enforces the caller↔component binding (delivered D10/TM-01) |
| Lambda → Cognito JWKS / Verified Permissions / Secrets Manager / DSQL / DynamoDB | AWS-internal | Least-privilege IAM per function (design §6: DSQL connect, `IsAuthorized` on the policy-store ARN, `GetSecretValue` scoped to the secret path, all five idempotency verbs — the m-0015 lesson); `cdk-nag` clean |
| Hub sweeper → `product_catalog_outbox` | AWS-internal (scheduled) | Delivered sweeper; table name regex-validated before interpolation; registry entry added additively |
| Custom resources (migrations, seed, M2M provisioner) | CFN-invoked | Idempotent get-or-create; provisioner writes the secret straight to Secrets Manager, returns only the client id (delivered asset with `secrets_guard`) |
| Future: `catalog-design` agent / MCP tools via AgentCore Gateway | — (seam only) | The OpenAPI contract doubles as the tool schema; agent writes must go through the same Cedar-gated API, never direct DB access (AGENTS.md §2.5) |

Not applicable to this change: outbound HTTP to caller-supplied URLs (**no SSRF
surface** — the only outbound call is the fixed hub publish URL from stack
config; service-link `href` is stored inert and never fetched); inbound
callback/webhook endpoints (none — no external-system integration); agents/MCP
tools and prompt injection (none — seam noted); TMF688 hub/listener registration
(delivered, consumed as-is).

## 3. STRIDE table

| # | Threat | Element | S/T/R/I/D/E | Likelihood / Impact | Required mitigation | Design covers? |
|---|---|---|---|---|---|---|
| T-1 | Forged/tampered token accepted | `galaxy_common.auth` (reused) | S | Low / High | RS256 pinning, `iss`, `exp`/`nbf`/`iat`, `token_use=access`, audience via `aud`-or-`client_id`, deterministic principal-kind rule (`sub == client_id` ⇒ Client) — all closed in ICA TM-01 and inherited as-is | Yes (delivered helper) |
| T-2 | M2M `Client` token used on a mutation route (or user token classified as Client) | Cedar policies + `galaxy_common.auth` | E | Low / Medium | Mutation policy requires `principal is User` + `catalogManager`; the delivered `adminFullAccess` also requires `principal is User`; Client principals are default-denied on mutations; kind rule is deterministic (ICA-08/ICA TM-01) | Yes (D8; policy text §4; delivered) |
| T-3 | M2M client publishes events impersonating another component (`source: urn:galaxy:<other>`) | Hub boundary + Cedar | S | Low / High | ADR-0003 dedicated client pinned by `name/productCatalogPublishBinding` to `context.sourceComponent == "product-catalog"`; the hub boundary validates the binding (delivered D10/TM-01: unbound source → 403 fail closed); shared `galaxy-dev-m2m` stays bound to `demo` | Yes (D9/ADR-0003) — build-verify with real Cedar (TM-02) |
| T-4 | Anonymous endpoint via forgotten auth wiring | `tmf_handler` wiring | E | Low / High | Auth required-by-default at handler construction (ICA TM-02 closure, delivered); all five routes use `auth=AuthConfig(...)`; the router answers unknown routes with TMF 404 | Yes (inherited; design §4 route table) |
| T-5 | **Mass assignment via merge-patch** — `version`, `familyName`, `id`, `href`, `createdAt` patchable; a content-key guard that lists only `{name, description, characteristics, serviceLinks}` would not fire on them, so `familyName`/`version` on an **active** version could be applied, breaking the versioning invariant change 4 depends on | PATCH handler + contract | T | Low / Medium | Explicit mutable-field allowlist `{name, description, characteristics, serviceLinks, lifecycleStatus}`; unknown keys → 400 `InvalidInput` naming the key (matching the `fields=` unknown-attribute convention); `familyName`/`version`/`id`/`href`/`createdAt`/`updatedAt` immutable after creation; same unknown-key rule on the create payload (`lifecycleStatus` already → 400) | **Yes — resolved** (design §3.5 allowlist + unknown-key check before the state 409s; contract `additionalProperties: false`; TM-01 closure) |
| T-6 | SQL injection via filters (`lifecycleStatus`, `name`), `fields=`, the `{id}` path param, or the family slug | `repository.py` | T | Low / High | Parameterized SQL only (AGENTS.md §8.4); `family_key` is a server-derived slug, never caller-controlled SQL; `fields=` is an allow-list applied as a post-query projection (unknown attribute → 400), never interpolated into SQL text; `{id}` is a UUID path param | Yes (design › Security; §3.2) — build-verify that `fields=` never reaches SQL text |
| T-7 | SSRF via service-link `href` or any registry-style URL | link storage; outbound path | S | Low / High | `href` is stored inert and never fetched; the only outbound call is the fixed hub publish URL from stack config; JWKS/VP/Secrets/token endpoints are fixed config, never request-derived | Yes (HLD Security) — forward note: change 2 must not dereference stored `href` without the integration-hub SSRF guard |
| T-8 | Secrets riding an event or an outbox row | `OutboxWriter`, `HubPublisher`, hub boundary | I | Low / High | `assert_no_secrets` runs before every outbox row is written (py-common, fail-closed) **and is re-run at the hub boundary** (delivered validation rule 6); rejection never echoes the value; Powertools redaction on logs | Yes (design › Security; delivered) |
| T-9 | M2M secret leaks via CFN state, logs, outputs or responses | M2M provisioner custom resource | I/D | Low / High | Delivered asset reused: secret written straight to Secrets Manager, only the client id returned to CFN; `secrets_guard` runs redaction on the log path and `assert_no_secrets` on the CFN response path (tested); stack outputs are `ApiEndpoint` + `M2MClientId` only | Yes (delivered asset; design §6) |
| T-10 | Policy-service outage converts to allow | `galaxy_common.policy` (reused) | R | Low / High | Fail closed: one VP call, no retry; timeout/error → 503 `PolicyServiceUnavailable` + `failed` audit; deny → 403 + `denied` audit; an audit-write failure propagates as a contained 500 — the request stays denied (ICA TM-05 closure) | Yes (verified in `packages/py-common/src/galaxy_common/policy.py`) |
| T-11 | Cross-tenant idempotency replay (caller B replays caller A's key) | `IdempotencyGateway` (reused) | S/R | Low / Medium | Effective key `{handler}#{principal}#{hash(resolved_key)}` with the principal from **verified** claims (contextvar set inside `tmf_handler`); failed commands do not consume their key (Powertools deletes the IN_PROGRESS record) | Yes (verified in `packages/py-common/src/galaxy_common/idempotency.py`) |
| T-12 | Delete-guard bypass (deleting a referenced or active version) | DELETE handler | T | Low / Medium | Same-transaction guards: `lifecycle_status <> 'active'` and `NOT EXISTS (product_spec_usage …)` → 409; DELETE is the only path that removes a spec (PATCH cannot delete; content replacement is state-gated); the `product_spec_usage` FK to `product_specification` is a DB-level backstop — a TOCTOU race with change 4's future writer surfaces as a contained 500, never a deletion | Yes (D6/§3.4) — race direction recorded, safe |
| T-13 | Versioning-invariant violation under concurrency (double version, mutated prior version) | Version-creation algorithm | T | Low / Medium | `UNIQUE(family_key, version_number)` is the guard: one INSERT wins, the loser gets 409 `AlreadyProcessed` (non-retryable by design); `max+1` computed inside the INSERT transaction; prior versions are never touched by construction; OCC exhaustion → 503, never a silent double-write | Yes (D2/§3.2) |
| T-14 | Event forgery / double-publish / lost event | Outbox + sweeper + hub | T/D | Low / Medium | Events reach the bus only through the hub boundary with the bound M2M client; outbox row written in the same transaction as the state change; publication is at-least-once with consumer dedupe on `data.eventId` (== envelope `id` == row id); conditional `UPDATE … WHERE published_at IS NULL` makes publisher/sweeper races effect-free; rejected transitions write nothing | Yes (D7/§5; delivered hub) |
| T-15 | DoS / flood (unauthenticated traffic, oversized payloads, deep paging) | HTTP API | D | Low / Low | Stage throttle 100 rps / 50 burst; `limit` ≤ 1000, `offset` ≥ 0; hub boundary bounds the envelope (≤250 KB, delivered); showcase volumes (≤10k versions, ≤100 events/day) | Yes (design §6; recorded) |
| T-16 | External customer users (PMs share the `galaxy-dev-users` pool) read the whole catalog, including drafts | Read routes (auth-only, D8) | I | Low / Medium | Accepted by design: the catalog is global with no scoping dimension and the data is internal/non-sensitive; `authorize()` makes adding a read decision a one-line change if a scoping dimension ever exists | Yes (accepted, recorded — see §6) |
| T-17 | Role revocation/demotion not effective until token expiry | `cognito:groups` claim | E | Medium / Medium | Bounded by the 60-min access-token lifetime (ICA TM-03 closure inherited); future `origin_jti` revocation | Yes (inherited, recorded) |
| T-18 | No audit trail of **successful** mutations (who created/changed/deleted what) | Audit coverage | R | Low / Low | Deny/failed are audited (delivered); successful transitions are traceable via the event stream, `updatedAt` and correlation-id logs; a per-mutation audit table is a later hardening item | Partial — recorded (see §6) |
| T-19 | Prompt injection / agent tool overreach via future MCP consumption | Seam (no agents in this change) | S | N/A now | No agents/MCP tools in this change. Forward obligation: the contract doubles as the `catalog-design` agent's tool surface — catalog content (name, description, characteristics, links) and event payloads are author-supplied text and must be treated as **untrusted tool output**; agent writes go through the same Cedar-gated API, never direct DB access (AGENTS.md §2.5) | Yes (seam recorded; forward obligation) |
| T-20 | Real-IAM gaps invisible to moto-based contract tests | Deploy smoke | — | Medium / Medium | Board m-0015 lesson: the design mandates ≥1 **real-AWS** command check (create with `Idempotency-Key` through the deployed stack) before "done"; the grant list copies the identity stack's five idempotency verbs verbatim | Yes (design §6 smoke; Migration Plan step 3) |
| T-21 | M2M secret has no rotation | Secrets Manager | I | Low / Low | Inherited from ICA TM-06: no rotation configured for showcase; Secrets Manager rotation is a later hardening item | Yes (recorded) |
| T-22 | Orphaned M2M client + secret after teardown | Cognito client, Secrets Manager | I | Low / Low | Provisioner delete is a no-op by design; the runbook removes client + secret explicitly on `cdk destroy` (ICA TM-06/T-21 pattern, noted in design §6) | Yes (recorded) |

## 4. Galaxy-specific checks

- **SSRF via registry URLs:** N/A and pass — the catalog makes **no outbound
  calls to caller-supplied input**. The only outbound HTTP is the fixed hub
  publish URL from stack config (`GALAXY_HUB_PUBLISH_URL`), plus JWKS/VP/
  Secrets Manager/token-endpoint calls that are all fixed config. The
  service-link `href` is stored inert and never fetched. Forward note: when
  change 2 adds link existence checking, it must check references against the
  service catalog's own data, not dereference stored `href` values; any future
  HTTP dereference lands behind the integration-hub SSRF guard (registered
  hosts only; no private/link-local/metadata ranges).
- **Callback spoofing:** N/A — no inbound callback endpoints and no
  HMAC/OAuth verification surface in this change (no external-system
  integration). The only inbound machine credential is the M2M token at the
  hub boundary (delivered, bound per ADR-0003). Pass.
- **IDOR:** N/A in the classic sense — the catalog is global with no
  customer/PM scoping dimension (D8); any authenticated caller reads the same
  data. The related exposure (external PM users reading internal catalog
  content) is T-16, accepted and recorded. Pass with the recorded scope.
- **Prompt injection / agent tool overreach:** N/A — no agents or MCP tools in
  this change. Seam recorded (T-19): the contract is kept strictly
  TMF620/TMF630-conformant so it doubles as the future AgentCore Gateway tool
  schema; when the `catalog-design` agent lands, catalog content and event
  payloads are untrusted tool output, and its writes must traverse the same
  Cedar-gated API (the tool surface inherits this change's authz by
  construction — a strength worth preserving).
- **Secrets in step results, logs or events:** no durable steps in this
  change. Events: `assert_no_secrets` runs publisher-side before every outbox
  row **and is re-run at the hub boundary** (delivered rule 6) — a direct
  `POST /publish` caller cannot bypass it; rejection never echoes the value.
  Logs: Powertools redaction inherited; the provisioner's `secrets_guard`
  covers the custom-resource log/response paths (delivered, tested). The M2M
  secret is read at run time, cached as a token (never the secret), and never
  logged, cached or returned. Pass.
- **Mass assignment in TMF PATCH:** closed — design §3.5 defines the explicit
  mutable-field allowlist `{name, description, characteristics, serviceLinks,
  lifecycleStatus}`; any other key (including the immutable-after-creation
  `familyName`/`version`/`id`/`href`/`createdAt`/`updatedAt`) → 400
  `InvalidInput` naming the key in every lifecycle state, checked **before**
  the state-based 409s; the contract's `additionalProperties: false` on
  `ProductSpecificationUpdate`/`ProductSpecificationCreate` makes
  Schemathesis exercise it (TM-01 resolved).
- **DLQ replay safety (idempotency):** covered — publication is at-least-once
  by design; consumers dedupe on `data.eventId` (== envelope `id` == outbox row
  id); the sweeper's conditional `published_at` update makes publisher/sweeper
  races effect-free; command idempotency is principal-scoped (T-11) and failed
  commands do not consume their key. Pass.
- **Fail-closed authz (verified in code):** `packages/py-common/.../policy.py`
  — deny → 403 + `denied` audit; VP timeout/error → 503 + `failed` audit, no
  retry; an audit-write failure propagates as a contained 500 and the request
  stays denied. The stack never sets `GALAXY_POLICY_FORCE_FAIL`. Holds.
- **Delete guard cannot be bypassed (verified):** DELETE is the only removal
  path; both guards run in the same transaction as the delete; the
  `product_spec_usage` FK is a DB-level backstop whose worst-case race outcome
  is a contained 500 (never a deletion). Holds, with the race direction
  recorded.

## 5. Findings

> **Re-verification pass (threat-model-reverify, 2026-12-05):** all three
> findings verified **RESOLVED** against the updated `design.md` (§3.5, §4, §6,
> §7, error model) and `contracts/openapi/product-catalog.yaml` (Redocly lint
> re-run clean). Resolution notes are appended to each row; the original fix
> guidance is kept for the record.

| Id | Severity | Area | Owner | Detail and fix guidance |
|---|---|---|---|---|
| TM-01 | **major** | Merge-patch mass assignment / immutability-guard bypass | technical-designer | `design.md` §3.5 splits the PATCH into content fields `{name, description, characteristics, serviceLinks}` and the lifecycle field `lifecycleStatus`, but never states the behavior for **any other key** — and `contracts/openapi/product-catalog.yaml`'s `ProductSpecificationUpdate` does not set `additionalProperties: false`. Worst case if the build applies a generic RFC 7386 merge-patch: `familyName` or `version` on an `active` version is not a "content field", so the 409 immutability guard never fires and the patch applies — moving a version between families or renumbering it, breaking the versioning invariant ("creating a new version never mutates prior versions"; "active versions are immutable") that change 4's order validation depends on. `id`/`href`/`createdAt` patchability corrupts resource identity. This is the ICA TM-04 class of gap, but with higher-stakes fields and no contract restriction. **Fix (LLD + contract):** (1) state an explicit mutable-field allowlist `{name, description, characteristics, serviceLinks, lifecycleStatus}`; (2) unknown keys → 400 `InvalidInput` naming the key (matching the `fields=` unknown-attribute convention — reject, do not silently ignore, so clients cannot assume a key applied); (3) `familyName`, `version`, `id`, `href`, `createdAt`, `updatedAt` are immutable after creation and never patchable in any state; (4) apply the same unknown-key rule to the create payload (`lifecycleStatus` is already → 400); (5) add `additionalProperties: false` to `ProductSpecificationUpdate` and `ProductSpecificationCreate` so Schemathesis exercises it; (6) unit-test hook: PATCH `{familyName: "x"}` and `{version: 99}` on a draft → 400, on an active version → 400 (not 409, not applied). Board: m-0056. **RESOLVED (re-verify):** design.md §3.5 now defines `MUTABLE_FIELDS = {name, description, characteristics, serviceLinks, lifecycleStatus}` and `IMMUTABLE_AFTER_CREATION = {familyName, version, id, href, createdAt, updatedAt}` as the single source of truth; any PATCH key outside the allowlist → 400 `InvalidInput` naming the key **in every lifecycle state**, and the validation order (404 → unknown-key 400 → transition 409 → content permission 409 → content validation 400 → apply) runs the unknown-key check **before** the state-based 409s, so `{familyName: x}` on an active version is a 400, never applied; Pydantic `extra="forbid"` mirrors the contract; the create payload is closed the same way. Contract: `additionalProperties: false` added to `ProductSpecificationUpdate` and `ProductSpecificationCreate` with updated descriptions; error model and Security summary updated; §7 unit-test hooks added (familyName/version → 400 on draft **and** active; create unknown-key; correlation-id > 128 → 400). Redocly lint re-run clean. |
| TM-02 | minor | Publish-binding policy creation mechanism | technical-designer | The Cedar policy text in §4 shows a literal `Client::<productCatalogM2mClientId>`, but the client id only exists at deploy time (the provisioner custom resource creates it). The delivered precedent (event-hub `DemoPublishBinding`, `infra/lib/event-hub-stack.ts:169`) interpolates the stack-output token into the `CfnPolicy` text — the build must do the same (token from `Custom::GalaxyProductCatalogM2MClient`'s `ClientId` output, CFN resolves it at deploy). Also resolve the internal inconsistency: Migration Plan step 1 says the **seed custom resource** creates the additive Cedar policies, while §6 lists **`CfnPolicy` ×2** as CDK constructs — pick the `CfnPolicy` route (matches the delivered precedent; the seed resource keeps only the role row + group). Build-verify with real Cedar: publish as `urn:galaxy:product-catalog` → accepted; the same client claiming any other source → 403 (the m-0015 lesson: moto cannot prove this). **RESOLVED (re-verify):** design.md §4's policy text now states `<ClientId>` is **not a literal** — the CDK interpolates the `Custom::GalaxyProductCatalogM2MClient` `ClientId` output token into the `CfnPolicy` definition text (CFN resolves it at deploy), citing the delivered `DemoPublishBinding` precedent; real-Cedar build verification is recorded (publish as `urn:galaxy:product-catalog` accepted; the same client claiming any other source → 403 fail closed). §6's `CfnPolicy ×2` row explicitly supersedes the Migration Plan step 1 seed-CR wording: the policies are CDK constructs, the seed resource carries only the `catalogManager` role row, the group is the declarative `CatalogManagerGroup`. |
| TM-03 | minor | Unbounded `X-Correlation-Id` | technical-designer | The contract's `CorrelationId` parameter has no `maxLength`, and the value flows into logs, audit entries and the event's `correlationid` extension. The hub boundary bounds the envelope body (≤250 KB, delivered) and Powertools structured logging mitigates injection, so the exposure is low — but bound it at the API boundary (e.g. ≤128 chars → 400 `InvalidInput`, or truncate + log the original length) so a caller cannot bloat every log line and event envelope. Add `maxLength: 128` to the contract parameter and one validation rule to the LLD. **RESOLVED (re-verify):** contract `CorrelationId` parameter now carries `maxLength: 128` with an updated description; design.md §4 adds a request-boundary validation rule (longer → TMF 400 `InvalidInput`, enforced alongside `resolve_correlation_id`); the error model lists it; §7 adds the `> 128 → 400` unit-test hook. |

### Accepted risks (recorded, no action)

- **Reads are auth-only (D8):** any valid pool token — including a customer
  PM's — reads the whole catalog including drafts. Accepted: the catalog is
  global with no scoping dimension and the data is internal/non-sensitive;
  adding a read decision is a one-line `authorize()` change when a scoping
  dimension exists. Revisit if catalog content ever becomes business-sensitive
  or customer-visible.
- **No audit of successful mutations:** deny/failed are audited; successful
  changes are traceable via events, `updatedAt` and correlation-id logs. A
  per-mutation audit table is a later hardening item.
- **Delete-guard TOCTOU vs change 4's future writer:** the same-transaction
  check plus the `product_spec_usage` FK backstop mean the worst race outcome
  is a contained 500, never a deletion of a referenced version.
- **`family_key` slug collisions:** two distinct family names that slugify
  identically share a family (accepted at showcase scale; the UNIQUE
  constraint still prevents version-number races).
- **DSQL `admin` role (ICA-12):** every function connects as `admin`; DB-level
  least privilege is not available in the delivered cluster pattern — inherited
  platform posture.
- **M2M secret rotation:** none (ICA TM-06 inheritance); teardown runbook
  removes client + secret explicitly.
- **Token revocation window ≤ 60 min** (inherited); role-removal window
  inherits the same bound (ICA TM-03).
- **`GALAXY_POLICY_FORCE_FAIL`:** test-only toggle, never set by the stack;
  availability-only effect (forces denial, never allow).
- **Pattern-based redaction** inherited from py-common is not exhaustive.
- **Event-hub fixes pending redeploy** (m-0044/m-0045/m-0046): the demo's
  "listener receives the event" leg is blocked on the `Galaxy-dev-EventHub`
  redeploy (Migration Plan step 0); the catalog's own legs are provable
  regardless. Not a security defect — recorded for sequencing.

## 6. Verdict

**PASS (re-verification).** All three findings are verified resolved against
the updated `design.md` (§3.5, §4, §6, §7, error model, Security summary) and
`contracts/openapi/product-catalog.yaml` (Redocly lint re-run clean):

- **TM-01 (major):** the merge-patch mutable-field allowlist is now the single
  source of truth; unknown/immutable keys → 400 naming the key in every
  lifecycle state, checked before the state-based 409s; the create payload is
  closed the same way; `additionalProperties: false` on both schemas; unit-test
  hooks added. The immutability-guard bypass path is closed.
- **TM-02 (minor):** the publish-binding `CfnPolicy` interpolates the
  provisioner's `ClientId` output token (event-hub `DemoPublishBinding`
  precedent); the `CfnPolicy` route explicitly supersedes the Migration Plan
  step 1 seed-CR wording; real-Cedar build verification is recorded (publish as
  `product-catalog` accepted, any other source 403 fail closed).
- **TM-03 (minor):** `X-Correlation-Id` bounded at 128 in the contract
  (`maxLength: 128`), the LLD request-boundary validation rule, the error model
  and the §7 test hooks.

No regressions: the rest of the design (D1–D10, state machine, versioning,
delete guard, outbox/event path, IAM grants, test design) is unchanged, and the
error model keeps every prior row. The design's security claims remain verified
against the delivered foundation as recorded in §4 (fail-closed Cedar,
principal-scoped idempotency, `assert_no_secrets` + hub-boundary re-check,
provisioner `secrets_guard`, no SSRF surface, delete-guard FK backstop).
Board thread m-0056 answered; the threat-model stage is closed.

*Original verdict (superseded):* CHANGES_REQUESTED on TM-01 (major, owner
`technical-designer`) — the merge-patch mutable-field allowlist was
unspecified and the active-version immutability guard did not cover
`familyName`/`version`. Fixed and verified as above.

```handoff
status: CHANGES_REQUESTED
change: add-product-catalog
stage: threat-model
agent: security-reviewer
summary: STRIDE-threat-modeled the TMF620 design against the delivered foundation and verified its security claims in code (fail-closed Cedar, principal-scoped idempotency, assert_no_secrets + hub-boundary re-check, provisioner secrets_guard, no SSRF surface, delete-guard FK backstop). One major finding: the merge-patch mutable-field allowlist is unspecified and the active-version immutability guard does not cover familyName/version, so a generic merge-patch application could mutate versioning invariants on an active version (TM-01, owner technical-designer; board m-0056). Two minors proceed with the build: the publish-binding Cedar policy must interpolate the deploy-time client id token (event-hub precedent) and be verified with real Cedar (TM-02), and X-Correlation-Id needs a length bound (TM-03).
artifacts:
  - openspec/changes/add-product-catalog/factory/threat-model.md
issues:
  - id: tm-1
    severity: major
    owner: technical-designer
    detail: design.md §3.5 + contracts/openapi/product-catalog.yaml: merge-patch mutable-field allowlist unspecified; unknown keys (version, familyName, id, href, createdAt) have no defined behavior and the active/retired immutability guard is keyed only on the four content fields, so familyName/version on an active version could bypass the 409 and be applied. Fix: explicit allowlist {name, description, characteristics, serviceLinks, lifecycleStatus}; unknown keys → 400 InvalidInput naming the key; familyName/version/id/href/createdAt immutable after creation; same rule on the create payload; additionalProperties: false on ProductSpecificationUpdate/Create; unit-test hooks. Full guidance in threat-model.md §5 TM-01; board thread m-0056.
  - id: tm-2
    severity: minor
    owner: technical-designer
    detail: design.md §4/§6: the publish-binding Cedar policy references a deploy-time client id shown as a literal; the build must interpolate the provisioner's ClientId output token (event-hub DemoPublishBinding precedent) and resolve the seed-custom-resource vs CfnPolicy inconsistency (use CfnPolicy); verify with real Cedar that the client publishes only as product-catalog (403 otherwise).
  - id: tm-3
    severity: minor
    owner: technical-designer
    detail: contracts/openapi/product-catalog.yaml CorrelationId parameter has no maxLength and the value flows into logs, audit entries and the event correlationid extension; bound it (e.g. ≤128 → 400) at the API boundary.
questions:
next: technical-designer
```
# Threat model — add-archetype-registry

- **Stage:** threat-model (security-reviewer) — **re-run, cycle 1** (fix
  verification + STRIDE re-run; original run 2026-12-26, CHANGES_REQUESTED:
  F-1 major, F-2/F-3/F-4 minor advisories)
- **Date:** 2026-12-26
- **Inputs:** `openspec/changes/add-archetype-registry/proposal.md`,
  revised `design.md` (HLD D1–D9 + Detailed design incl. the F-1…F-4 fixes:
  migration 0066 `service_catalog_registry_guard`, rewritten Concurrency,
  Workflows A/B/E, Integration allowlist/exhaustion rules, Security and IAM,
  Error model, Test design hooks), 32 requirements / 119 scenarios specs,
  `contracts/openapi/{product-catalog,service-catalog}.yaml` (unchanged),
  `contracts/asyncapi/service-catalog.yaml` (unchanged),
  revised `docs/adr/0034-archetype-and-modifier-registry-service-catalog.md`
  (Decision item 8, Consequences),
  `docs/adr/0035-catalog-registry-validation-edges-forwarded-token.md`,
  `docs/architecture/architecture-brief.md`, AGENTS.md §2.5 / §7 / §8.2–§8.6,
  and the delivered `service-catalog` / `product-catalog` code, Cedar policies
  and IAM grants in `infra/lib/{service,product}-catalog-stack.ts`,
  `services/service-catalog/src/service_catalog/*`,
  `services/product-catalog/src/product_catalog/*`, and `packages/py-common`.
- **Scope note:** the security weight is **integrity of the catalog governance
  vocabulary** (archetype/modifier definitions, the product-specification
  declaration, pattern reservation and retirement guards), the **new reverse
  cross-catalog edge** (`product-catalog` → `service-catalog` via an SSM-resolved
  URL with the caller's forwarded token), and **fail-closed authorization /
  availability behaviour**. No customer, order, PII, payment or agent surface
  exists in this change.
- **Board threads raised and closed by the raiser:** m-3136 (major, challenge,
  verified + closed), m-3138 / m-3137 / m-3135 (minor advisories, resolved).

## 1. Assets and data classification

| Asset | Where | Classification | Notes |
|---|---|---|---|
| Archetype definitions (`code`, `status`, base `pattern_id`, `ponr_milestone`, `applicable_modifiers`, variant rules/conditions) | DSQL `service_catalog_archetype`, `service_catalog_archetype_variant` | **Internal — integrity-critical** | The change's governance core (OM-ARC-01, OM-LIF-01): who is allowed to fulfil which archetype, with which pattern and PONR boundary. Integrity > confidentiality. |
| Modifier definitions (`code`, `value_type`, `minimum`/`maximum`, `allowed_values`, `effect`, `status`) | DSQL `service_catalog_modifier` | **Internal — integrity-critical** | Value domains gate every product-specification declaration; a poisoned domain admits invalid product declarations. |
| Product-specification declaration (`archetype_code`, `modifiers` jsonb) | DSQL `product_specification` (new nullable columns) | **Internal — integrity-critical** | Every product version must declare a valid archetype + applicable modifiers; drives resolution and future orchestration. |
| Fulfillment pattern versions / steps (PONR flag, name) | existing DSQL pattern tables | **Internal — integrity-critical** | Single source of truth for the PONR boundary (D2); published content immutable. |
| Configuration audit records (actor, action, old/new values, correlation id) | `service_catalog_audit_record`, `product_catalog_audit_record` | Internal — integrity-critical, low confidentiality | Append-only, read-only collection; registry rows carry `environment='dev'` (documented). Carries Cognito sub `created_by`. |
| Outbox rows and registry events (`ArchetypeStateChangeEvent`, `ModifierStateChangeEvent`) | `service_catalog_outbox` → event-hub publish boundary → EventBridge | Internal | Payload = `id`, `code`, `name?`, `status` only; no secrets. |
| Idempotency records (`galaxy-idempotency`) | existing DynamoDB table | Operational | Principal-scoped effective key (`build_effective_key`, verified); stored response is catalog definitions only; 24 h TTL. |
| Cognito subs / M2M client ids | audit rows, events | Internal, non-sensitive | Same classification as delivered audit trails. |
| Secrets (M2M client secrets) | AWS Secrets Manager `galaxy/dev/{service,product}-catalog/m2m-client-secret` | **Secret** | Existing, unchanged, runtime-resolved in memory only, reused for hub publish. **No new secret.** |
| Caller bearer tokens (forwarded across the new edge) | request memory only | **Secret** | Forwarded verbatim as `Authorization`; must never be logged, echoed, or put in errors/events/audit. |
| Model API keys / provider profiles | — | **None in this change** | No agents, no model profiles. |
| Customer / order / payment data | — | **None** | Catalogs hold no customer-scoped data; no per-customer dimension exists. |

No PII, customer data, credentials or model API keys cross this change's
surfaces. The security weight is integrity of the governance vocabulary and
correct authorization/serialization.

## 2. Trust boundaries and entry points

| # | Boundary / entry point | Direction | AuthN | AuthZ | Notes / design coverage |
|---|---|---|---|---|---|
| TB-1 | Public clients → API Gateway HTTP API → router Lambdas (`.../serviceCatalogManagement/v5`, `.../productCatalogManagement/v5`) | inbound | Cognito JWT (RS256, cached JWKS, `token_use=access`, audience = PKCE web client + component M2M ids); handler-side `tmf_handler` auth required-by-default → 401 | handler-side Cedar on mutations (see map below); reads/resolution auth-only | **New routes:** `GET/POST /archetype`, `GET/PATCH /archetype/{id}` (no DELETE), `GET/POST /modifier`, `GET/PATCH /modifier/{id}` (no DELETE), `GET /archetypeResolution`; product-catalog `productSpecification` gains required `archetype`/`modifiers`, `archetype` filter, `fields=` exposure. All new routes reuse the existing `{proxy+}` route and router `_ROUTES` dispatch. Design › Handlers, › Contracts. |
| TB-2 | **`product-catalog` → `service-catalog` (new reverse edge)** | outbound cross-component | Forwarded caller bearer token (the human caller's own JWT), `X-Correlation-Id`, `traceparent` | peer re-validates JWT/audience; registry reads are auth-only (no Cedar on reads) | Fixed base URL resolved from SSM (D4), validated against the pinned API Gateway host/path allowlist before use/cache (F-4 fix); at most 2 bounded GETs per declaration validation; 1 s connect / 3 s total, 1 MiB cap, no redirects, no retries, closed/bounded parsing, code pattern validated before URL construction, token never logged. Any failure → 503 `UpstreamUnavailable` naming the registry, nothing stored. ADR-0035, design › Integration (L1426–1453), › Security and IAM. |
| TB-3 | `service-catalog` → `product-catalog` (existing edge, extended) | outbound cross-component | Forwarded caller bearer token | peer re-validates JWT/audience | Extended with paged `list_active_product_specs` (all environments, `lifecycleStatus=active`, optional `archetype` filter, `fields=archetype,modifiers`); shared 3 s deadline, ≤ 10 pages, 1 MiB/page, no redirects/retries; collection must be exhausted (`remaining == 0`), else 503 (F-2 fix). Design › Integration (L1401–1425), Workflow B/C. |
| TB-4 | Lambdas → Aurora DSQL | outbound | IAM auth token (`dsql:DbConnect`/`DbConnectAdmin`, cluster-scoped) | — | Parameterized SQL only; OCC retry wrapper; fixed SQL literals; `fields=`/filters never interpolated into SQL; `jsonb` columns evaluated in memory (never filtered/sorted). Local registry invariants serialized by the shared `service_catalog_registry_guard` row with validation inside the OCC-retried transaction body (F-1 fix). Design › Data model (L969–989), › Concurrency (L1063–1093). |
| TB-5 | Lambdas → Verified Permissions / Cognito JWKS | outbound | — | allow-only Cedar, `authorize` fail closed (deny → 403, VP error → 503) | Delivered `galaxy_common.policy.authorize`; new action `manageArchetypeRegistry`. Design › Security and IAM. |
| TB-6 | Lambdas → event-hub publish boundary | outbound | Existing dedicated service-catalog M2M client + Secrets Manager secret (unchanged) | hub validates source shape, type/source consistency, Cedar `publishEvent` bound to `sourceComponent=service-catalog` | Post-commit; outbox row written in the same DSQL transaction; publish failure absorbed, sweeper republishes (at-least-once). Delivered boundary reused, no new identity. Design › Events, › Integration. |
| TB-7 | Event bus → registered TMF688 listeners | outbound | Delivered hub | — | No new consumers; payload `id`/`code`/`name?`/`status`; listeners treat events as untrusted data and dedupe on `eventId`. |
| TB-8 | **`product-catalog` Lambda → SSM Parameter Store (new)** | outbound | IAM `ssm:GetParameter` scoped to the deterministic parameter ARN (exact, no wildcard); no runtime role holds `ssm:PutParameter` | — | Non-secret standard `String` endpoint URL, written only by CloudFormation/deployment; resolved once per execution environment, validated against the pinned API Gateway host/path allowlist before use and cache (rejected URL never cached); missing/malformed/out-of-allowlist/unreachable → 503 `UpstreamUnavailable` naming the registry (F-4 fix). Build verification asserts no role policy has `ssm:PutParameter` (L1497–1504, L1580–1590; test hooks L1675–1681). Design › Configuration, › Security and IAM. |
| TB-9 | CloudFormation ContentSeed custom resources → DSQL | inbound (CloudFormation invoke) | IAM only (no HTTP/JWT surface) | seed role: DSQL admin on existing cluster | Idempotent direct inserts in final state (no peer calls, no outbox rows/events); deterministic UUIDv5 ids; same delivered pattern. Design › Handlers, › Migration Plan, D9. |
| TB-10 | Event-hub outbox sweeper → `service_catalog_outbox` | inbound (IAM) | IAM (scheduled) | delivered | Republish unpublished rows after 60 s; table already registered; zero change. |

**Not present in this change (verified absent from design, contracts and proposal):**
no CPQ M2M command edge, no callback/webhook receiver, no connector / integration-hub
registry URL / JSONata mapping / simulator, no durable executions or plan items (⇒ no
step results, no `wait_for_callback`, no DLQ of plan items, no 1-year rollover), no
new SQS queue/DLQ, no new stack/HTTP API/Lambda/secret/audience, no UI or AppSync
channel, no agents or MCP tools (proposal Out of scope), no new third-party dependency.

**Cedar action map (existing policy store; validation mode OFF):**

| Route | Action | Context | Expected decision |
|---|---|---|---|
| `POST /archetype`, `POST /modifier` | `manageArchetypeRegistry` (new, fail-closed) | none (definitions are environment-less) | `principal is User` and roles ∋ `admin` \| `serviceDesigner`; any other principal implicit deny → 403; Client principal fails the type guard → 403; VP error → 503 `PolicyServiceUnavailable` |
| `PATCH /archetype/{id}`, `PATCH /modifier/{id}` | `manageArchetypeRegistry` | none | same |
| product-catalog create/update/transition (`test`/`active`) | `manageProductSpecification` (existing) | payload environment (create) / pre-read environment (update) — delivered `has`-guarded dev-only forbid | `catalogManager` + admin; otherwise 403; non-dev forbidden 403 |
| promotion approve | `approveCatalogPromotion` (existing) | none | admin only (`adminFullAccess` blanket; no permit) |
| promotion rollback | `rollbackCatalogPromotion` (existing) | none | `serviceDesigner` + admin |
| All reads (`GET /archetype`, `/modifier`, `/archetypeResolution`, product collection/item reads) | none | — | any valid access token; unauthenticated → 401 |

## 3. STRIDE table

Likelihood/impact at showcase scale (human-driven, low-concurrency configuration
volume). "Covered" cites the design location that implements the mitigation;
**No/Partial** rows from the original run are findings in §6; all four are
closed and verified in cycle 1 (see the re-run status table).

### Spoofing

| ID | Threat (STRIDE) | Affected element | L | I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|---|
| S-1 | Forged/missing/expired JWT reaches a new or changed route (reads included) | TB-1, all new routes | M | M | Delivered Cognito validation (RS256, cached JWKS, `token_use`, audience, expiry); handler-side auth required-by-default → 401 TMF Error before any work | **Yes** — design › Security (Authentication), › Handlers; delivered `tmf_handler`; smoke "unauthenticated → 401" |
| S-2 | M2M / `Client` principal mutates the registry | Cedar `manageArchetypeRegistry` | M | H | `principal is User` type guard short-circuits a Client principal and fails closed (delivered ICA-08); roles check on Users only | **Yes** — D7, design › Security and IAM (policy text pinned) |
| S-3 | Forged `ArchetypeStateChangeEvent` / `ModifierStateChangeEvent` from another component or unbound client | TB-6, hub boundary | L | M | Existing hub boundary validates source shape, type/source component consistency and Cedar `publishEvent` bound to `sourceComponent`; this change adds no identity; outbox row written only inside the committing transaction | **Yes** — design › Events, › Integration; delivered hub boundary reused |
| S-4 | Replay of a captured user JWT | TB-1 | L | M | Delivered Cognito validation + short access-token TTL (delivered platform); no new token path | **Yes** — delivered `galaxy_common.auth`, unchanged |
| S-5 | Caller spoofing another principal across the forwarded-token edge | TB-2/TB-3 | L | M | The caller's **own** bearer token is forwarded verbatim; peer re-validates issuer/signature/audience; no service credential or client-asserted identity is sent; tokens never logged | **Yes** — ADR-0005/ADR-0035, design › Integration (Headers forwarded), › Security |
| S-6 | SSM endpoint parameter tampering redirects the forwarded caller token to a hostile https host | TB-8 → TB-2 | L | H | Pinned host/path allowlist validated before use/cache (https, no userinfo/query/fragment, port 443 or absent, execute-api host for us-east-2, exact v5 base path); rejected URL never cached; exact-ARN `ssm:GetParameter`; only CloudFormation/deployment writes the parameter, no runtime `ssm:PutParameter` | **Yes (F-4 fix)** — design › Integration (L1430–1437), › Security and IAM (L1497–1504), › Configuration (L1584–1590) |

### Tampering

| ID | Threat (STRIDE) | Affected element | L | I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|---|
| T-1 | Mass assignment: smuggle `status`/`id`/`href`/`created_by`/timestamps on create, mutate immutable `code`/`valueType`, set `status` on create | create/patch handlers, closed models | M | M | Closed Pydantic models (`extra="forbid"`); `ArchetypeCreate`/`ModifierCreate` reject `status`; `ArchetypeUpdate`/`ModifierUpdate` closed allow-lists, immutable `code` (and `valueType`) → 400; `created_by`/timestamps server-derived; `null` values → 400 | **Yes** — design › Contracts, › Handlers, Workflow B step 1 |
| T-2 | SQL injection via `code`/`status`/`archetype` filters, `fields=`, path ids or JSON payloads | all DSQL access | L | H | Parameterized SQL only (AGENTS §8.4); fixed SQL literals; `fields=` and filters never interpolated; canonical UUID path ids; `jsonb` evaluated in memory only | **Yes** — design › Security (Input validation and SSRF), › Data model, › Handlers |
| T-3 | Delete smuggled in (hard-delete a definition or its variants) | router dispatch, contract, SQL | L | M | No DELETE operation in contract or router for `/archetype[/{id}]` and `/modifier[/{id}]` (unmatched method → TMF 404 via delivered `_match`/router handler); no DELETE statement for definition tables; variant `DELETE` only inside same-transaction replacement; retire-never-delete | **Yes** — D6, design › Contracts (L765–768), › Handlers (L1231–1234) |
| T-4 | Reactivation of a retired definition (resurrection) | `status` state machine | L | M | `retired → active` detected from loaded row before any update → 409; same-status re-application no-op (no event); no reactivation path | **Yes** — design Workflow B step 3, › Error model, spec scenario |
| T-5 | Duplicate `code` created under a race | `UNIQUE(code)` constraints | M | L | DB constraint arbitrates (`23505` → 409 naming the existing definition); uniqueness holds irrespective of status; idempotency for same-key replays | **Yes** — design › Data model, › Concurrency (L1041–1044) |
| T-6 | **Local invariant write skew**: concurrent registry writes both pass validation and commit, breaking reservation / active-modifier / published-pattern invariants | archetype/modifier create/edit, pattern retirement guard | **M** | **H** | Serialize every write that changes registry references with a guard row (delivered `*_promotion_family_guard` pattern) in the same transaction and run local validation inside the OCC-retried transaction body | **Yes (F-1 fix)** — shared `service_catalog_registry_guard` row upserted first in every archetype/modifier write and `PatternService.update` retirement transaction; rules 4a–4g and local guards inside the OCC-retried body; loser re-validates and returns clean 400/409 (design › Data model L969–989, › Concurrency L1063–1093, Workflows A/B/E L1126–1309, ADR-0034 decision 8) |
| T-7 | Cross-database guard vs product-spec activation write skew (an edit/retire and an activation race) | guard handlers ↔ product-catalog activation | L | M | Both handlers re-read the peer and re-validate immediately before the OCC-retried write transaction; residual sub-second window accepted at showcase volume | **Yes (accepted residual)** — design Risks (L202–207), › Concurrency (L1045–1053), ADR-0035 decision 4 |
| T-8 | Outbox row diverges from committed state (event without change, or change without event) | same-transaction outbox | L | M | State change (definition row + variants) and outbox row commit in one DSQL transaction; outbox rows written through the repository unit-of-work listener so an OCC-aborted attempt is discarded; zero events on every rejection path | **Yes** — design › Events, › Data model, › Concurrency (L1034–1037) |
| T-9 | Configured PONR milestone / variant condition drift from the pattern's PONR step | archetype validation, resolution | L | H | Referenced patterns must be `published` with exactly one named `ponr`-flagged step; default/override milestone must equal the step's name; step id derived at resolution from immutable published pattern content; defensive 409 if content violates the invariant | **Yes** — D2, design Workflow A step 4, Workflow C steps 4–6 |
| T-10 | Modifier domain edit leaves an active archetype variant condition referencing a no-longer-allowed value | modifier PATCH guard | L | M | Local active-archetype check required for modifier domain edits | **Yes (F-3 fix)** — Workflow B step 4d evaluates every active archetype's `patternVariants[].condition` against the candidate definition on enumerated `allowedValues` edits → 409 naming the archetype (design L1208–1216, guard rules item 6 L1384–1393, test hook L1668–1674) |
| T-11 | Audit record tampering or deletion | `*_audit_record` tables, `auditRecord` routes | L | H | Delivered append-only audit: read-only collection (write methods refused 405 by router), no DML path outside committing transactions; new entity types extend the CHECK vocabulary | **Yes** — delivered audit path reused, design › Data model (0063–0065), › Contracts |
| T-12 | Idempotency key collision across principals (one caller replays another's key) | `IDEMPOTENCY_TABLE_NAME` | L | H | Effective key includes handler + authenticated principal `sub` + SHA-256 of the key (verified `packages/py-common/src/galaxy_common/idempotency.py:154` `build_effective_key`); principal comes from the verified caller contextvar, never a header | **Yes** — design › Idempotency, › Security (delivered gateway verified) |
| T-13 | Guard reads only part of the active-spec collection (page cap / deadline hit) and evaluates a partial set → invalidating edit allowed | `list_active_product_specs` paging | L | M | Treat collection not exhausted within the page/time budget as 503 fail-closed, never a partial evaluation | **Yes (F-2 fix)** — requires present/consistent `X-Total-Count`/`X-Result-Count`, returns only when `remaining == 0`; cap/deadline before exhaustion or inconsistent headers → 503 naming product-catalog, never a partial list (design L1408–1425, Workflow B step 3 L1187–1190, Error model L1612, test hooks L1635–1637) |

### Repudiation

| ID | Threat (STRIDE) | Affected element | L | I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|---|
| R-1 | Operator denies creating / editing / retiring a definition or changing a declaration | audit rows | M | L | One immutable audit row per accepted create/edit/retire in the same transaction: actor from the verified JWT (`created_by` server-derived, never payload), action, prior/new values (edit), correlation id; product-catalog audits declaration old/new | **Yes** — design Workflow A step 5, B step 7, › Handlers, › Contracts (audit vocabulary) |
| R-2 | Rejected operation leaves no audit trace (probe deniability) | audit / events | M | L | Deliberate spec rule: rejected operations write nothing (audit or outbox); CloudWatch access logs + correlation id remain the probe record | **Yes (accepted)** — spec scenarios, design › Security (Governance integrity) |
| R-3 | Caller-supplied `created_by` / actor forged in payload | create payload / audit | L | M | Closed create models exclude identity/timestamps; actor derived from token; `assert_no_secrets` runs before audit insert (verified `galaxy_common/audit.py:486`) | **Yes** — design › Handlers, › Contracts |
| R-4 | Resolution / reads not audited (can't prove who resolved) | resolution read | L | L | Read-only and side-effect-free by spec (no audit, no event); delivered catalog reads are similarly unaudited; correlation id on every request | **Yes (accepted)** — spec "Resolution has no side effects", design Workflow C |

### Information disclosure

| ID | Threat (STRIDE) | Affected element | L | I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|---|
| I-1 | Any valid token (incl. customer-project-manager / M2M) reads archetype, modifier and resolution data | read routes | M | L | Intentional by spec ("Any authenticated caller can read"), matches delivered catalog read model; data is catalog definitions only — no PII, no customer data, no secrets | **Yes (accepted residual R-2)** — design › Security (Data classification), D7 |
| I-2 | Existence oracle via unknown ids / codes | item routes, resolution | L | L | Non-UUID path ids → 404; unknown UUID → 404; resolution unknown version → 404 `ResolutionNotFound`; mutations role-gated; UUIDs not enumerable | **Yes** — design › Handlers, › Error model |
| I-3 | Secret / token leaks into logs, events, audit rows or persisted state | outbox, audit, logs, errors | L | H | No new secrets; `assert_no_secrets` before every audit/outbox row (verified `galaxy_common/events.py:315`, `galaxy_common/audit.py:486`); forwarded token held in memory per request, never logged, failures raised `from None`; error messages name status classes/offending items only | **Yes** — design › Security (Secrets, Input validation), › Error model; delivered writers verified |
| I-4 | Error responses leak internals (stack traces, SQL, policy detail, peer headers/body) | error model, cross clients | L | M | TMF-shaped errors; 500 generic; peer non-200 mapped to fixed `503 UpstreamUnavailable` naming only the peer and status class; clients `raise ... from None` | **Yes** — design › Error model (L1468–1477), › Integration |
| I-5 | Cross-environment leak via guard 409 naming a `prod` spec version id | guard error message | L | L | Product-catalog reads are already auth-only for any valid token; naming a version id adds no data the caller cannot read; no customer dimension exists | **Accepted, noted** — consistent with delivered read model |
| I-6 | Prompt injection via future agent/MCP tools built on these read shapes | future surface | — | — | No agents/MCP tools in this change; future consumers must treat registry output as untrusted and inherit the caller's token for side-effecting tools (AGENTS §2.5) | **N/A — obligation recorded (R-6)** — design › Agents and MCP, › MCP and agents |

### Denial of service

| ID | Threat (STRIDE) | Affected element | L | I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|---|
| D-1 | Oversized payload / arrays / descriptions bloat rows, reads and events | body, Pydantic models, DDL CHECKs | L | M | Router body limit (64 KB delivered); Pydantic bounds (variants ≤ 20, condition pairs ≤ 20, applicableModifiers ≤ 20, allowedValues ≤ 50, descriptions ≤ 2000, codes ≤ 64); DDL CHECKs; response caps 1 MiB | **Yes** — design › Contracts, › Data model, › Security; delivered router/modules verified |
| D-2 | Mutation flooding exhausts DSQL / idempotency table | write paths | L | L | Mutations role-gated (serviceDesigner / catalogManager); existing HTTP API throttle (100 rate / 50 burst); `Idempotency-Key` required on create; OCC retry bounded (5 attempts) | **Yes** — design › NFRs, › Security and IAM; stack throttle verified |
| D-3 | VP outage blocks mutations | Cedar path | L | M | Fail closed → 503 `PolicyServiceUnavailable`; reads that need only local data stay available | **Yes** — design › Security (Fail-closed), NFRs |
| D-4 | Peer catalog outage blocks mutation paths (availability coupling) | TB-2/TB-3 | M | M | Explicit fail-closed 503 naming the peer; bounded timeouts (1 s connect / 3 s total), no retries, no retry storms; read-only local operations stay available | **Yes (accepted trade-off)** — design Risks, NFRs, ADR-0035 consequences |
| D-5 | Guard scan amplification (many active specs) makes registry edits slow / times out | guard collection read | L | M | Shared 3 s deadline, ≤ 10 pages, 1 MiB/page cap, fail-closed 503 on timeout or non-exhausted collection | **Yes (F-2 fix)** — design › Integration (L1408–1425), Error model (L1612) |
| D-6 | OCC serialization conflicts / retry exhaustion | all write transactions | L | L | Bounded jittered-retry wrapper (5 attempts) → 503; outbox row discarded on aborted attempt; shared guard-row collisions handled by the same retry; exhaustion → 503 with nothing stored | **Yes (F-1 fix)** — design › Concurrency (L1063–1093), Error model (L1613) |
| D-7 | Hub outage delays or drops events | outbox + sweeper | L | L | Outbox row persists in the committed transaction; existing sweeper republishes; 200 response unaffected by publish failure; listeners at-least-once | **Yes** — design Flow 4, › Events, NFRs |

### Elevation of privilege

| ID | Threat (STRIDE) | Affected element | L | I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|---|
| E-1 | Caller without the service-designer role mutates the registry | Cedar `manageArchetypeRegistry` | M | H | One fail-closed Cedar decision per mutation before any validation/load; permit only `User` with `serviceDesigner` (admin via blanket); deny → 403; VP error → 503 | **Yes** — D7, design › Security and IAM (policy text pinned), Workflow A step 2 |
| E-2 | VP misconfiguration / outage silently allows a mutation (fail-open) | `authorize` decision path | L | H | Allow-only VP; explicit ALLOW required; `authorize` maps VP error/timeout to 503 `PolicyServiceUnavailable`, never a silent allow; `GALAXY_POLICY_FORCE_FAIL` test hook pins the 503 | **Yes** — delivered `galaxy_common.policy.authorize` verified, design › Security and IAM, test hooks |
| E-3 | `User` lacking `roles` errors open or is granted; `Client` bypasses roles check | Cedar policy | L | H | `principal is User` guard short-circuits non-User principals (fails closed); a User without `roles` gets no ALLOW → deny; validation mode OFF but smoke pins allowed/denied rows | **Yes** — design › Security and IAM, deploy smoke (catalogManager 403, serviceDesigner 201, no DELETE 404) |
| E-4 | Reuse of `catalogManager` / `manageProductSpecification` to mutate the registry, or of `manageServiceCatalog` semantics | Cedar actions, router resources | L | H | Distinct new action `manageArchetypeRegistry`; catalogManager is not permitted it; permission is by action, not by caller-supplied resource; identity reference schema updated | **Yes** — D7, design › Security and IAM (policy text), spec scenarios |
| E-5 | Environment escalation: authoring `test`/`prod` content bypassing promotion | product-catalog authoring, promotion | L | H | Registry definitions are environment-less (no dev/prod scope); product-catalog mutations keep `manageProductSpecification` + delivered `has`-guarded dev-only forbid; approval gate unchanged | **Yes** — D7, ADR-0034 decision 5, delivered policy verified (`ServiceCatalogDevOnlyAuthoringForbid`) |
| E-6 | Approval-gate bypass via a stale registry edit / concurrent activation | promotion approval, registry guards | L | M | Guards revalidate active declarations across all environments and fail closed; approval copies the declaration verbatim (VS-ADV-1 accepted residual); cross-db skew accepted (T-7); local skew closed by F-1 fix | **Yes (F-1 fix)**; VS-ADV-1 accepted residual (R-3) — design Workflows A/B/D/E, R-1/R-3 |
| E-7 | Non-deploy principal writes the SSM endpoint parameter | TB-8 | L | H | No runtime role holds `ssm:PutParameter`; parameter written only by CloudFormation/deployment; build verification asserts it | **Yes (F-4 fix)** — design › Security and IAM (L1497–1504), › Configuration (L1584–1590), test hooks (L1675–1681) |
| E-8 | Concurrent write race defeats the governance invariant (reservation / retirement guard) | DSQL transactions | M | H | Guard-row serialization + in-transaction revalidation | **Yes (F-1 fix)** — design › Concurrency (L1063–1093), Workflows A/B/E, test hooks L1644–1659 |

## 4. Common checks

| Check | Result | Evidence |
|---|---|---|
| **SSRF on user-influenced URLs** | **Pass (F-4 fix verified)** — no user-supplied URL or host is fetched anywhere. Cross-catalog base URLs are fixed configuration / SSM-resolved (`GALAXY_PRODUCT_CATALOG_URL`, `GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER`); the SSM-resolved URL must pass the deployment-fixed allowlist (https, no userinfo/query/fragment, port 443 or absent, execute-api host for us-east-2, exact `/tmf-api/serviceCatalogManagement/v5` path) before use and cache, else 503 before any outbound request (rejected URL never cached); lookup codes validated against the pinned `^[a-z][a-z0-9-]{0,63}$` pattern before URL construction and URL-encoded; path ids canonical UUIDs; no redirects; timeouts and 1 MiB response caps; stdlib `http.client`; exact-ARN `ssm:GetParameter` and no runtime `ssm:PutParameter`. | design › Integration (L1426–1457), › Security (L1540–1551), › Security and IAM (L1497–1504); delivered `product_catalog_client.py:46,136,147` verified; `infra/lib/service-catalog-stack.ts` audience/API wiring verified |
| **Callback spoofing / replay** | **N/A** — no callback receiver, webhook or `wait_for_callback` in this change. Idempotent commands instead: create requires `Idempotency-Key` (principal-scoped, 24 h); PATCH retirement replay is a state-idempotent no-op (no second event); events are at-least-once with consumer dedupe on `eventId`. | design › Idempotency, › Events, › Security (Callback authentication: n/a); `router.py` handler verified |
| **IDOR / tenant isolation** | **N/A by design** — catalog data has no customer dimension (no customer-scoped object exists to enumerate). Read routes are authentication-only by spec ("Any authenticated caller can read"), consistent with delivered catalog reads; definitions carry no PII/customer data. Mutation routes are Cedar-gated. | design › Security (Authorization, Data classification), D7; specs (`service-catalog` "Any authenticated caller can read") |
| **Injection (SQL, command, template, prompt)** | **Pass** — parameterized SQL only (AGENTS §8.4; fixed SQL literals; `fields=`/filters are post-query/in-memory); no `eval`/`exec`; no JSONata, template, expression or JSON-path evaluation of untrusted input (variant conditions are plain `modifier`/`value` pairs evaluated by equality in Python); no prompt/LLM surface. | design › Data model, › Security (Input validation); contracts (closed models); delivered sql patterns |
| **Secrets in logs, events or persisted state** | **Pass** — no new secret. Existing M2M client secret stays in Secrets Manager, read at runtime in memory only; caller bearer token is forwarded and never logged/echoed; errors are `from None` and name only status classes/offending item; `assert_no_secrets` runs before every audit and outbox row (verified call sites); SSM parameter is a non-secret endpoint URL. | design › Security (Secrets, Input validation), › Data model (Outbox); `packages/py-common/src/galaxy_common/events.py:315`, `audit.py:486`; `product_catalog_client.py:76,147` |
| **Mass assignment** | **Pass** — create payloads closed and reject `status`; patch payloads closed allow-lists, immutable `code` (and `valueType`) → 400, `null` → 400, unknown keys → 400; `id`, `href`, `@type`, timestamps and `created_by` server-owned; product-catalog `ProductSpecificationCreate` closed, `ProductSpecificationUpdate` allow-list; `environment` immutable as delivered. | design › Contracts, › Handlers, Workflow B step 1; contracts on disk (verified closed schemas per LLD) |
| **Unsafe deserialization** | **Pass** — JSON only via Pydantic v2 closed models (`extra="forbid"`); peer responses parsed into bounded/closed views (unknown/missing optional fields → `None`/empty), 1 MiB cap; no pickle/yaml/object hooks; variant `condition`/`allowedValues` jsonb parsed into typed models before evaluation. | design › Integration, › Security; delivered client `_parse` bounded (verified) |
| **Replay safety of retried messages** | **Pass** — idempotency effective key = `handler#principal#sha256(key)` (verified `idempotency.py:154`), failure does not consume the key, replay returns the stored original response; `PATCH` retirement replay is a same-status no-op (no duplicate event); OCC retries re-run one transaction body atomically; outbox/sweeper events are at-least-once with `eventId` dedupe; no new consumer/DLQ. | design › Idempotency, › Events, › Concurrency; delivered idempotency verified |
| **Dependencies** | **No new third-party dependency** — stdlib `http.client`, existing boto3 / Pydantic v2 / psycopg. `uvx pip-audit` and `npm audit --omit=dev` run at review-security. | design › Security (Dependency audits), › Integration |
| **Frontend** | **N/A** — no UI, no AppSync channel, no browser storage (proposal Out of scope). | design › UI |
| **AI features** | **N/A in this change** — no agents, MCP tools, model profiles or evals; read shapes are TMF630-style for future MCP exposure; obligations recorded in R-6. | design › Agents and MCP, › MCP and agents |

## 5. Galaxy-specific checks

| Check | Result | Evidence |
|---|---|---|
| **SSRF via registry URLs** (allowlist; block private/link-local/metadata) | **Pass (F-4 fix verified)** — no integration-hub registry URL, connector, simulator or JSONata mapping in this change. Cross-catalog URLs are fixed config/SSM; the SSM-resolved URL is validated against the pinned API Gateway host/path allowlist before use/cache (fail-closed 503, never cached); codes pattern-validated before URL construction; no redirects; bounded responses; exact-ARN `ssm:GetParameter` only, no runtime `ssm:PutParameter`. | design › Integration (L1426–1457), › Security (L1540–1551); TB-2/TB-8; test hooks L1675–1681 |
| **Callback spoofing** (HMAC/OAuth, replay protection) | **N/A** — no callback/webhook endpoints, no `wait_for_callback`; only inbound edge is the Cognito-authenticated REST API. | design › Security (Callback authentication), › Workflows |
| **IDOR** (PM sees only assigned customers, Verified Permissions) | **N/A for customer scoping** — no customer dimension; verification reads are `ProductCatalogClient.get_product_spec(version_id)` with canonical UUID and auth-only read model. Mutation authorization is Cedar `manageArchetypeRegistry` / delivered product catalog actions. | design › Security (Trust boundaries, Authorization), D7 |
| **Prompt injection through tool outputs/documents; agent tool overreach** | **N/A in this change** — no agents/MCP tools; future agent consumers must treat registry and tool output as untrusted and route side-effecting tools through the `identity-access` permission model, inheriting the caller's token. | design › Agents and MCP, › MCP and agents; R-6 |
| **Secrets in durable step results, logs or events** | **Pass** — no durable executions/steps; registry events carry `id`/`code`/`name?`/`status`; `assert_no_secrets` before outbox/audit writes (verified); token forwarded only in memory and never logged; M2M secret only in Secrets Manager. | design › Events, › Security (Secrets), › Data model; `events.py:315`, `audit.py:486` |
| **Mass assignment in TMF PATCH** | **Pass** — closed allow-lists (`ArchetypeUpdate`, `ModifierUpdate`); immutable `code`/`valueType` → 400; `status` transition rules (retired→active 409); `null` → 400; unknown keys → 400; arrays replaced wholesale; actor/timestamps server-owned. | design › Contracts, Workflow B step 1, › Error model |
| **DLQ replay safety** (idempotency) | **Pass** — no new queues/DLQs; registry create idempotency principal-scoped and required; retirement replay no-op with one event per actual transition; events at-least-once via delivered sweeper, consumers dedupe on `eventId == data.eventId`. | design › Idempotency, › Events; delivered `IdempotencyGateway` verified |
| **Fail-closed attention / availability coupling** | **Pass (F-2 fix verified)** — every peer failure path (timeout, 5xx, 401/403, malformed, oversize, redirect, guard collection not exhausted within the page/time budget or inconsistent `X-Total-Count`, SSM missing/malformed/out-of-allowlist, OCC exhausted) maps to TMF 503 naming the peer with nothing stored/audited/published; fail-closed Cedar 503 on VP outage; reads needing only local data stay available. | design Workflow B step 3 (L1187–1190), D flow, › Error model (L1612–1613), › NFRs |
| **Governance integrity (retire-never-delete, no reactivation, pattern guard)** | **Pass (F-1 fix verified)** — no DELETE route/statement; retired→active 409; pattern-retirement guard spans all archetypes (active and retired) with base+variant indexed queries; guards write no audit/event on rejection; local invariants (pattern reservation, referenced-pattern published, active modifier references, variant-condition values) serialized by the shared guard row with validation inside the OCC-retried transaction body (Workflow A/B/E, concurrency test hooks L1644–1659). | design D6/D8, › Data model (L969–989), › Concurrency (L1063–1093), › Handlers, › Contracts |
| **Least-privilege IAM** | **Pass (F-4 fix verified)** — one new exact-ARN `ssm:GetParameter`; no runtime `ssm:PutParameter` (parameter written only by deployment/CloudFormation; build asserts no role policy contains it); no new DSQL/DynamoDB/Secrets/VP grant; ServiceCatalog router IAM unchanged; ContentSeed/migration roles unchanged; no new always-on resource, VPC or NAT; `cdk-nag` must stay clean (devops build check). Note: `dsql:DbConnectAdmin` is cluster-wide (DSQL offers no finer grant) — accepted delivered ICA-12 pattern. | design › Security and IAM (L1487–1504), › Configuration (L1580–1590); `infra/lib/service-catalog-stack.ts` verified; V-6 |

## 6. Findings

**Re-run status (cycle 1):** all four findings are **CLOSED** — verified in the
revised `design.md` and `docs/adr/0034`; board threads m-3136 (verified +
closed), m-3138 / m-3137 / m-3135 (resolved). No blocker or major remains.

| ID | Severity | Owner | Status | Verified fix (revised artifact) |
|---|---|---|---|---|
| F-1 | major | technical-designer | **CLOSED** | migration 0066 `service_catalog_registry_guard` (design L969–989); Concurrency rewritten — guard row upserted first in every archetype/modifier write and `PatternService.update` `published → retired` transaction, rules 4a–4g and local guards inside the OCC-retried transaction body, loser re-validates and returns clean 400/409, exhaustion 503 (L1063–1093); Workflow A/B moved authoritative validation into the transaction (L1126–1229); new Workflow E for pattern-retirement serialization (L1296–1309); ADR-0034 decision 8 + Consequences (ADR L115–125, L151–159); concurrency test hooks incl. mutation check and invariant reads (L1644–1659) |
| F-2 | minor | technical-designer | **CLOSED** | ProductCatalogClient requires present/consistent `X-Total-Count`/`X-Result-Count`, returns only when `remaining == 0`, page cap/deadline-before-exhaustion or inconsistent headers → 503 naming product-catalog, never a partial list (design L1408–1425); Workflow B step 3 failure list (L1187–1190); Error model 503 row (L1612); fake-peer test hooks (L1635–1637) |
| F-3 | minor | technical-designer | **CLOSED** | Workflow B step 4d evaluates active archetypes' `patternVariants[].condition` against the candidate definition on enumerated `allowedValues` edits → 409 naming the archetype, nothing stored (design L1208–1216, guard rules item 6 L1384–1393); test hook `install=pro` + unused-value still 200 (L1668–1674) |
| F-4 | minor | technical-designer | **CLOSED** | ServiceCatalogClient validates the SSM-resolved URL against the deployment-fixed allowlist before use/cache — `https`, no userinfo/query/fragment, port absent/443, host `^[a-z0-9]+\.execute-api\.us-east-2\.amazonaws\.com$`, path exactly `/tmf-api/serviceCatalogManagement/v5` — fail-closed 503 before any outbound request, rejected URL never cached (design L1430–1437); no runtime `ssm:PutParameter`, deployment/CloudFormation writes only, build assertion (L1497–1504, L1584–1590); test hooks (L1675–1681) |

### F-1 — Local registry invariants are not serialized; DSQL snapshot write skew breaks reservation and reference guards (**major**) — CLOSED (verified, cycle 1)

- **Where (original filing):** `design.md` › Detailed design › *Concurrency, OCC
  hot spots and write-skew* (L1032–1053); Workflow A steps 4–5 (L1074–1103,
  reservation rule 4g L1094–1097); Workflow B steps 4–7 (L1117–1145); pattern
  retirement guard D8 (L167–178, L471–483); DDL L871–951. Current fixed lines in
  the re-run table and the Verified fix below.
- **Explanation:** every local cross-row invariant is checked against a read
  snapshot taken **before** the write transaction (Workflow A step 4 is a
  separate read transaction; Workflow B step 4–5 read then write). The design
  calls out snapshot isolation allowing write skew in Context (L28) and
  AGENTS.md §8.4, and mitigates only the *cross-database* guard-vs-activation
  edge (L202–207, L1045–1053). But same-database OCC detects **write-write**
  conflicts on the same rows, not read-write skew on other rows; the design
  explicitly intends "no hot shared rows" (L1038–1044), and the only
  uniqueness constraints are `uq_sc_archetype_code` / `uq_sc_modifier_code` and
  per-archetype `uq_sc_archetype_variant_position`. Concrete concurrent
  failures (all human-driven service-designer writes):
  1. **Pattern reservation:** two `POST /archetype` with different codes and the
     same base (or variant) published pattern. Both read the active-archetype
     set without the other's row and pass rule 4g (L1094–1097); both insert and
     commit → two **active** archetypes reference one pattern, violating
     fulfillment-patterns "A fulfillment pattern is reserved by one active
     archetype" (MUST NOT).
  2. **Published-pattern guard:** `PATCH /fulfillmentPattern/{id}` → `retired`
     racing `POST`/`PATCH /archetype` referencing that pattern. The retirement
     guard reads the archetype tables (no row yet); the create validates the
     pattern is `published` (L1079–1081). Both commit → an active archetype
     references a retired pattern, violating "Archetypes are expressed by
     published fulfillment patterns".
  3. **Modifier references:** `PATCH /modifier/{id}` retirement or domain edit
     racing `POST`/`PATCH /archetype` adding that code to `applicableModifiers`
     or to a variant condition. Both pass → an active archetype references a
     retired modifier (violating "Archetype applicable modifiers are active
     modifier definitions") or a variant value no longer allowed (violating
     "Pattern variants bind modifier conditions").
- **Required mitigation (design change):** serialize every transaction that
  writes an archetype/modifier definition (create, edit, retire) **and** every
  fulfillment-pattern retirement with one shared guard row, exactly the
  delivered `*_promotion_family_guard` precedent
  (`services/product-catalog/src/product_catalog/promotions.py:127–130`;
  `services/service-catalog/src/service_catalog/promotions.py:150`):
  - add a tiny guard table migration (e.g. `service_catalog_registry_guard
    (guard_key text PRIMARY KEY, row_version bigint)`, one seeded row, DSQL
    rules respected — new migration after 0065) and upsert
    `row_version = row_version + 1` at the start of the transaction;
  - run local validation rules 4a–4g and the local guards **inside the
    OCC-retried transaction body after the guard upsert**, so a conflicting
    writer fails with a serialization conflict, retries (≤ 5 with jittered
    backoff), re-reads the winner's committed row and returns a clean 400/409
    naming it (nothing stored on loss);
  - state it in the LLD Concurrency section (replace the "no hot shared rows"
    reasoning) and add concurrency test hooks: two concurrent archetype creates
    over the same pattern → exactly one 201 and one 400 naming the other
    archetype; pattern retirement vs archetype create → one wins, the other
    409/400; modifier retirement and modifier domain edit vs archetype
    create/edit → one wins, the other 409/400; invariant reads assert no
    violation.
  - ADR-0034 consequences/risk (and ADR-0035 risk if referenced) should be
    aligned by the solution-architect; the LLD text and test hooks are the
    technical-designer's.
- **Verified fix (cycle 1):** migration `0066_service_catalog_registry_guard.sql`
  (guard_key PK, row_version, updated_at) with the fixed-literal upsert and
  constant guard key `archetype-registry` (design L969–989); Concurrency section
  now states that every transaction creating/editing/retiring an archetype or
  modifier and `PatternService.update` when `published → retired` upserts the
  guard row first inside the OCC-retried transaction body, with rules 4a–4g and
  local guards after the upsert; the loser collides (40001), retries (≤ 5,
  jittered), re-reads the winner's committed rows and returns a clean 400/409
  naming it (nothing stored; exhaustion 503), replacing the "no hot shared
  rows"/last-writer-wins reasoning (design L1063–1093); all three races are
  covered by the Workflows A/B/E changes (L1126–1309) and concurrency test hooks
  (L1644–1659); ADR-0034 decision 8 and Consequences updated (ADR L115–125,
  L151–159). Board m-3136 verified and closed.
- **Owner:** `technical-designer` (design.md LLD; ADR note with
  `solution-architect`). Raised on the board as **m-3136**.
- **Severity:** **major** (violates MUST invariants that are the core of
  OM-ARC-01 and the registry's reference guards; cheap, proven fix).

### F-2 — Guard collection read truncation at the page/time budget is not fail-closed (**minor, advisory**) — CLOSED (verified, cycle 1)

- **Where (original filing):** `design.md` › Integration `ProductCatalogClient`
  extension (L1291–1307, esp. L1294–1296 "paged … until exhausted with a shared
  3 s total deadline and at most 10 pages"); Workflow B step 5 failure mapping
  (L1126–1129); Risks (L215–218). Fixed at L1408–1425 (see Verified fix).
- **Explanation:** the guard must consider active product-specification
  declarations in every environment (spec "Registry reference guards span all
  environments and fail closed"). The failure list covers timeout, 5xx,
  401/403, malformed and oversize, but not **hitting the 10-page cap (or the
  deadline) before the collection is exhausted**. If the client returns the
  partial first ≤ 1000 items, the guard evaluates an incomplete declaration set
  and can allow an invalidating edit or retirement — a silent fail-open path for
  the all-environment guard. Showcase volume (a few hundred versions) is far
  below the cap, hence minor.
- **Fix guidance:** pin that a collection not exhausted within the page/time
  budget raises `TmfApiError(DOWNSTREAM_UNAVAILABLE, reason="UpstreamUnavailable")`
  → 503 naming product-catalog, nothing stored/audited/published; check
  `X-Total-Count` against accumulated items and treat remaining > 0 after the
  cap as failure; add a test hook with a fake peer returning more pages than the
  cap and one with a deadline expiry.
- **Verified fix (cycle 1):** `ProductCatalogClient.list_active_product_specs`
  requires present, consistent `X-Total-Count`/`X-Result-Count`, computes
  `remaining = X-Total-Count - (offset + len(items))` and returns only when
  `remaining == 0`; page-cap or shared deadline with `remaining > 0`, or
  missing/malformed/inconsistent headers, raises 503 `UpstreamUnavailable`
  naming product-catalog and never returns a partial list (design L1408–1425);
  Workflow B step 3 failure list (L1187–1190), Error model 503 row (L1612) and
  fake-peer test hooks (L1632–1637) updated. Advisory thread m-3138 resolved.
- **Owner:** `technical-designer`. Raised as board **m-3138**.

### F-3 — Modifier domain edit can leave an active archetype variant condition referencing a disallowed value (**minor, advisory**) — CLOSED (verified, cycle 1)

- **Where (original filing):** `design.md` Workflow B step 5/6 (L1123–1138:
  modifier value-domain edits trigger the peer active-spec read; step 6
  explicitly said "A modifier domain edit runs the active-specification check
  (peer read) and no local active-archetype reference check"); validation rule
  4e (L1088–1093). Fixed at L1208–1216 (see Verified fix).
- **Explanation:** an edit to an enumerated modifier's `allowedValues` can
  remove a value that no active product-specification declares but that an
  **active archetype's `patternVariants[].condition`** uses. The guard passes
  and the save-time invariant "every variant condition value is allowed by the
  modifier definition" is broken; the variant becomes unreachable and any later
  save of that archetype fails rule 4e until corrected. (Integer modifiers
  cannot appear in conditions, so only enumerated domains are affected.)
- **Fix guidance:** on modifier domain edits (not only retirement), load active
  archetypes locally and evaluate their variant conditions against the candidate
  definition; any invalid condition → 409 `StateConflict` naming the archetype,
  nothing stored; add a unit test (`install=pro` condition, `pro` removed while
  no active spec declares it). Alternative: record it explicitly as an accepted
  residual in the design/ADR.
- **Verified fix (cycle 1):** Workflow B step 4d (design L1208–1216) evaluates
  every active archetype's `patternVariants[].condition` against the candidate
  modifier definition on an enumerated `allowedValues` edit; any condition whose
  modifier is the edited modifier and whose value is no longer allowed → 409
  `StateConflict` naming the archetype, nothing stored (integer modifiers cannot
  appear in conditions); guard/validation rule 6 aligned (L1384–1393); unit-test
  hook (L1668–1674) covers `install=pro` and an unused-value removal still 200.
  Advisory thread m-3137 resolved.
- **Owner:** `technical-designer`. Raised as board **m-3137**.

### F-4 — SSM-resolved registry URL is the destination for the forwarded caller token; pin host allowlist and parameter write least privilege (**minor, advisory**) — CLOSED (verified, cycle 1)

- **Where (original filing):** `design.md` Integration `ServiceCatalogClient`
  (L1308–1329, headers/base URLs L1330–1333); Security and IAM (L1361–1369,
  L1436–1443). Fixed at L1430–1437, L1497–1504, L1584–1590 (see Verified fix).
- **Explanation:** the base URL read from
  `/galaxy/<env>/service-catalog/api-endpoint` decides where the caller's
  forwarded `Authorization` bearer token is sent. The design validates the URL
  as an `https` absolute URL and grants the product-catalog role exactly
  `ssm:GetParameter` on the exact ARN (good), but does not pin an expected
  host/path shape (e.g. API Gateway `execute-api.us-east-2.amazonaws.com`) and
  does not state that no runtime role holds `ssm:PutParameter`. A principal able
  to write the parameter (or a deploy misconfiguration) could redirect forwarded
  user JWTs to another https host — token exfiltration until token expiry.
  Likelihood is low (SSM parameter is deployment-owned, no IAM users per
  AGENTS §7), impact high if it happens.
- **Fix guidance (defense-in-depth):** in `ServiceCatalogClient`, validate the
  resolved URL host against a deployment-fixed allowlist pattern (API Gateway
  host + expected base path) before first use, failing closed as 503; and in the
  Security and IAM section state and verify (build IAM check / `cdk synth` /
  `cdk-nag`) that only the deployment role writes the parameter and no runtime
  role holds `ssm:PutParameter`.
- **Verified fix (cycle 1):** `ServiceCatalogClient` validates the resolved URL
  against the deployment-fixed allowlist before use or caching — scheme exactly
  `https`; no userinfo/query/fragment; port absent or 443; host
  `^[a-z0-9]+\.execute-api\.us-east-2\.amazonaws\.com$`; path exactly
  `/tmf-api/serviceCatalogManagement/v5` — any out-of-allowlist URL or
  parameter fetch/missing/malformed value fails closed 503 naming the registry
  **before any outbound request**, and a rejected URL is never cached (design
  L1430–1437); Security and IAM (L1497–1504) and Configuration (L1584–1590) state
  only CloudFormation/deployment writes the parameter and no runtime role holds
  `ssm:PutParameter`, with an infra assertion; test hooks (L1675–1681) cover
  out-of-allowlist host/port/path/scheme and the IAM assertion. Advisory thread
  m-3135 resolved.
- **Owner:** `technical-designer` (design); `devops-engineer` (build
  verification V-6). Raised as board **m-3135**.

## 7. Residual risks

| ID | Risk | Disposition |
|---|---|---|
| R-1 | Cross-database guard-vs-activation write skew (registry edit/retire racing a product-specification activation) | **Accepted** per ADR-0035 decision 4 and design Risks: both handlers re-read the peer immediately before the OCC-retried write transaction and re-validate; residual sub-second window at human-driven showcase volume. Resolution reports stale declarations as 409; the next guard/lifecycle mutation catches them. Not fixable across two DSQL clusters without a coordinator. |
| R-2 | Auth-only reads: any valid token (incl. customer-project-manager or M2M) reads archetype/modifier definitions and resolution output | **Accepted by spec** ("Any authenticated caller can read"), consistent with delivered catalog read model; data is catalog definitions with no PII/customer data. |
| R-3 | **VS-ADV-1:** pre-change active product-specification versions with no declaration; backfill covers deterministic seed rows only; promotion approval copies the declaration verbatim with no registry read | **Accepted spec-level residual** (proposal assumption, validation advisory VS-ADV-1). Build note: pin the guard behaviour when an active row lacks a declaration (design says missing optional fields yield `None`/empty — state whether that row is ignored or yields 409) and assert post-backfill that every active seed row has a declaration (V-4). |
| R-4 | **VS-ADV-2:** a new active archetype may reuse a published pattern held by a retired archetype (reservation is scoped to active archetypes; pattern-retirement guard covers all archetypes) | **Accepted spec-level residual** (design Risks; validation advisory VS-ADV-2). |
| R-5 | M2M callers whose token is not in product-catalog's audience (e.g. service-ordering/orchestration) calling `archetypeResolution` fail closed 503 | **Accepted** ADR-0035: no audience added; every current caller is human (`serviceDesigner`/`catalogManager`) with the PKCE web client already in both audiences. Future M2M resolution consumers need an additive audience entry. |
| R-6 | Future agent/MCP tools built on these read shapes could over-reach or be prompt-injected | **Out of this change's scope** (no agents/MCP tools). Obligations for later changes: inherit the caller's own token; treat registry/modifier/pattern strings as untrusted data; side-effecting tools stay behind the `identity-access` Cedar permission model; callers' tokens never placed in prompts or tool logs. |
| R-7 | Registry audit rows carry `environment = 'dev'` for environment-less definitions | **Accepted, documented** (design L993–996); column stays `NOT NULL`; data-quality only. |
| R-8 | Retired definitions remain content-editable (same-status re-application applies content edits), mirroring the delivered reference-data behaviour | **Accepted precedent** (ADR-0021/ADR-0034); every edit is audited; retired archetypes cannot be resolved and are not referenced by valid active declarations. |
| R-9 | A pattern referenced by any archetype (even retired) can never be retired; patterns accumulate | **Accepted by spec** (design Risks); designers publish a new pattern version. |
| R-10 | All service-catalog registry writes (and pattern retirements) serialize on the single `service_catalog_registry_guard` row; a burst of concurrent writes retries ≤ 5 and then returns 503 | **Accepted trade-off** (ADR-0034 Consequences L151–156; design Concurrency L1085–1093): one tiny hot row, no lock/wait/deadlock, only OCC collisions; human-driven registry write volume (< 5 ops/s) makes this acceptable; OCC exhaustion maps to a contained 503 with nothing stored/audited/published. |

## 8. Build-stage verification checklist

- **V-1 (backend/test, F-1):** concurrency tests for the guard-row serialization
  in the extended `concurrentdb.py` harness: two concurrent archetype creates
  over the same pattern (exactly one 201, one 400 naming the other); pattern
  retirement vs archetype create (one wins, the other 409/400); modifier
  retirement and modifier domain edit vs archetype create/edit (one wins, the
  other 409/400); a mutation check suppressing the guard upsert must make the
  invariant test fail; post-scenario invariant reads assert no violated
  invariant; OCC conflict on every attempt → 503 with no outbox row.
- **V-2 (backend/test):** negative route tests — `DELETE`, `PUT` and any
  non-{GET,POST,PATCH} method on `/archetype[/{id}]` and `/modifier[/{id}]`
  answer the delivered TMF 404 (and `/archetypeResolution` only GET); no DELETE
  statement for definition tables exists in the new modules; variant DELETE only
  in the same-transaction replacement.
- **V-3 (backend/test):** fail-closed matrix on every guarded route and
  product-catalog create/patch/transition/rollback: peer timeout / 5xx / 401-403
  / malformed / oversize / SSM missing or malformed / URL outside the allowlist
  (F-4) / page cap or deadline before exhaustion / inconsistent `X-Total-Count`
  (F-2) → 503 naming the peer; nothing stored, no audit, no outbox; OCC
  exhausted → 503.
- **V-4 (backend/test):** backfill parity and idempotency (migration 0032
  literals = `seed_ids()`); assert every active seed row carries a declaration;
  pin the guard behavior for a legacy active row with no declaration (R-3).
- **V-5 (backend/test + deploy smoke):** Cedar rows — `serviceDesigner` 201,
  `catalogManager` 403 on registry mutation, customer-project-manager 403,
  M2M `Client` 403, VP outage (`GALAXY_POLICY_FORCE_FAIL`) → 503, unauthenticated
  → 401, any valid token reads 200; `manageArchetypeRegistry` policy string and
  reference-schema entry present in `identity-stack.ts`; product-catalog
  permission matrix unchanged.
- **V-6 (devops):** `npx cdk synth` + `cdk-nag` clean with zero new
  acknowledgments; confirm the single new `ssm:GetParameter` exact ARN, that no
  stack/runtime role policy contains `ssm:PutParameter` (F-4), the SSM parameter
  is created by the ServiceCatalog stack, no new secret/audience/stack/function/
  queue; deploy smoke sequence from design L1701–1710 including the 403/404/SSM
  resolve rows.
- **V-7 (backend/test):** outbox/event assertions — exactly one event on create
  or retirement, zero on rejection/content edits; `assert_no_secrets` exercised
  on the new writers; event payload carries only `id`/`code`/`name?`/`status`
  and the CloudEvents extensions; correlation id propagated to peer calls.
- **V-8 (backend/test):** cross-client security tests — no redirects, 1 MiB cap,
  1 s/3 s timeouts, header sanitisation (CR/LF/NUL), token never logged, error
  mapping to `503 UpstreamUnavailable` with no upstream body/headers, `code`
  pattern validated before URL construction and URL-encoded, `fields=` never in
  SQL; F-3 modifier domain-edit guard unit test; SQL parameterization review of
  the new repository module.
- **V-9 (review-security):** `npm audit --omit=dev` and `uvx pip-audit` (no new
  dependency expected); secret grep
  (`api[_-]?key|secret|password|token` assignments) over new files; confirm
  threads m-3136, m-3135, m-3137, m-3138 closed.
- **V-10 (frontend):** N/A — no UI files change.

## 9. Verdict

**PASS (re-run cycle 1 — all findings closed).** The design covers the spec's
security requirements: authentication on every new/changed route (delivered
Cognito handler-side auth), fail-closed Cedar `manageArchetypeRegistry`
(`principal is User`, serviceDesigner / admin only, no M2M path), structural
retire-never-delete (no DELETE route or statement), closed payloads against mass
assignment, bounded/parameterized input handling, fail-closed cross-catalog
reads with fixed configured URLs, no new secrets or identities, transactional
outbox with `assert_no_secrets`, and principal-scoped idempotency (all verified
against the delivered code/stack). All four prior findings are closed and
verified in the revised design/ADR: F-1 (major) is closed by the shared
`service_catalog_registry_guard` row serialization (migration 0066) with local
rules 4a–4g and local guards run inside the OCC-retried transaction body for
every archetype/modifier write and fulfillment-pattern retirement (Workflows
A/B/E, ADR-0034 decision 8, concurrency test hooks incl. mutation check); F-2
is closed by requiring collection exhaustion (`remaining == 0`) with 503
fail-closed otherwise; F-3 by the modifier domain-edit local guard against
active archetype variant conditions; F-4 by the pinned API Gateway host/path
allowlist validated before use/cache plus the no-runtime-`ssm:PutParameter`
IAM statement and build assertion. Remaining risk is limited to the recorded
accepted residuals: cross-database guard-vs-activation write skew (R-1),
auth-only catalog reads (R-2), VS-ADV-1 and VS-ADV-2 (R-3/R-4), M2M resolution
audience fail-closed (R-5), future agent/MCP obligations (R-6), audit
`environment='dev'` (R-7), retired-definition editability (R-8), pattern
accumulation (R-9) and the single guard-row hot-row trade-off (R-10). Threads
m-3136, m-3135, m-3137, m-3138 are closed by the raiser. No source files
changed.

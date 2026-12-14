# Threat model — add-reference-data-management

> **Stage:** threat-model (security-reviewer, after LLD). **Baseline:** AGENTS.md §7/§8.6.
> **Inputs:** `proposal.md`, `design.md` (HLD + LLD), `specs/{product-catalog,service-catalog}/spec.md`,
> `contracts/openapi/{product-catalog,service-catalog}.yaml` (referenceData blocks present),
> `contracts/asyncapi/{product-catalog,service-catalog}.yaml`, ADR-0021, board m-1500 (HLD) + m-1582 (LLD).
> **Scope:** one `referenceData` TMF630-style resource family per catalog component
> (`vendor`/`accessProvider`/`reasonCode` on product-catalog; `milestoneCode`/`jeopardyCode` on service-catalog)
> with CRUD (no DELETE), outbox events, one new Cedar action, and a Studio screen.

## 1. Assets and data classification

| Asset | Classification | Notes |
|---|---|---|
| Reference-data entries (`code`, `name`, `description`, `attributes`) | **Internal operational vocabulary** — low sensitivity | No PII, no customer data, no secrets (design › Security). Retired entries stay readable by design (audit trail). |
| Entry integrity / governance rule (OM-CAT-19 no-catch-all) | **Integrity asset** — the change's whole purpose | A catch-all value ("Generic"/"Unknown") in orders, fallout or jeopardy handling destroys traceability downstream (roadmap #6, #14). |
| Downstream consumer trust (#6 capability routing, #14 KPI codes, orchestration milestone codes) | **Future consumers** — not built here | The registry is their source of vocabulary; poisoning here propagates there. |
| `created_by` (caller `sub`), audit entries | Audit data | Server-derived from the verified JWT, never caller-supplied. |
| M2M publish secret (existing, per component) | **Secret** | Reused unchanged; resolved at runtime in memory only; `assert_no_secrets` guards outbox rows. No new secret of any kind. |
| Idempotency records (`galaxy-idempotency`) | Operational | Principal-scoped keys; 24 h TTL; delivered table, unchanged. |

No customer-scoped data exists in this change (no customer dimension on catalog data — product-catalog D8),
so there is no IDOR-style cross-customer read surface to model here.

## 2. Trust boundaries and entry points

| # | Boundary / entry point | Direction | AuthN | AuthZ | Design coverage |
|---|---|---|---|---|---|
| TB-1 | Internet → API Gateway HTTP API (`{API_BASE}/{proxy+}`) → router Lambda, new `/referenceData` routes | inbound | Cognito JWT, RS256 cached JWKS, handler-side (`tmf_handler` `auth=auth_config()` required-by-default) → 401 TMF Error on every route, read and write alike | mutations: Cedar `manageReferenceData` (fail closed); reads: token only (D5) | HLD › Security; LLD › Handlers, §Security and IAM |
| TB-2 | Lambda → DSQL (shared cluster, new tables) | outbound | IAM auth token (`dsql:DbConnect`), no VPC | cluster-scoped grants cover new tables (verified in `infra/lib/product-catalog-stack.ts`: grants target the cluster ARN, not per-table) | LLD › Security and IAM › IAM |
| TB-3 | Lambda → hub publish boundary (`POST /tmf-api/event/v4/publish`) | outbound | each component's existing dedicated M2M client + Secrets Manager secret (no new identity) | hub validates envelope: `source` shape, type/source component consistency, Cedar `publishEvent` with `sourceComponent` → unbound client denied 403, absent/invalid source fails closed (verified in `services/event-hub/src/event_hub/publish.py`) | LLD › Integration; design › Events |
| TB-4 | Lambda → Cognito JWKS / Verified Permissions | outbound (AWS-internal) | — | VP allow-only; `authorize` fail closed | py-common `policy.py` (verified) |
| TB-5 | Hub outbox sweeper → outbox tables (recovery) | inbound (IAM) | IAM | delivered, zero change (both tables already registered) | design › Migration Plan step 2 |
| TB-6 | Galaxy Studio (browser) → API | inbound | Cognito PKCE, in-memory tokens | server Cedar decides; UI mirrors but never enforces | LLD › UI |
| TB-7 | Future consumers (#6, #14) via REST reads / events | inbound (planned) | their choice | their changes | seam only; noted as residual risk R-3 |

**Not present in this change (verified against design + contracts):** no callback/webhook receiver,
no CPQ M2M command edge, no connector/registry URL (⇒ no SSRF surface — the only outbound URL is the
fixed hub publish endpoint from stack config), no JSONata/mapping templates, no agent/MCP tool calls,
no durable executions (⇒ no step results, no DLQ of plan items), no new stack/HTTP API/Lambda/queue/secret.

## 3. STRIDE table

Legend — L/I: likelihood/impact (L/M/H). "Covered" = the design already specifies the mitigation, with a pointer.

### Spoofing

| ID | Threat | Affected element | L/I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|
| S-1 | Unauthenticated caller hits any `/referenceData` route (read or write) | TB-1, all routes | M/L | 401 TMF Error on every route; handler-side auth required-by-default so 401s keep the TMF body | **Yes** — LLD › Handlers (`auth=auth_config()` required-by-default), Error model row 1; smoke step "unauthenticated call → 401" |
| S-2 | M2M system client (client-credentials token) creates/patches/retires entries | Cedar policy, mutations | M/H | `principal is User` only — a Client principal has no `roles`, type guard short-circuits and fails closed | **Yes** — LLD › Security and IAM (delivered ICA-08 pattern); build smoke must show system client denied on mutation |
| S-3 | Forged `ReferenceDataStateChangeEvent` published by another component or an unbound client | TB-3, hub boundary | L/M | Hub validates `source` shape + type/source component consistency + Cedar `publishEvent` bound to the claimed component; unbound → 403, absent/invalid source fails closed | **Yes** — delivered hub boundary (verified in `services/event-hub/src/event_hub/publish.py`); this change reuses each component's existing M2M identity, no new publish binding |
| S-4 | Replay of a captured user JWT to mutate the registry | TB-1 | L/M | Delivered JWT validation (RS256, `token_use=access`, audience check); token TTL bounded | **Yes** — delivered `galaxy_common.auth`, unchanged |

### Tampering

| ID | Threat | Affected element | L/I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|
| T-1 | **Catch-all token slips the OM-CAT-19 validator** (case variants, PATCH-renamed `name`, whitespace padding, unicode homoglyphs/fullwidth) | shared py-common validator; create + patch paths | L/M (write is role-gated; impact = the change's core governance rule) | Case-insensitive match on `code` AND `name` at **create and patch**; reserved list frozen constant + env override; 400 naming the value, nothing stored, no event | **Partially** — case variants, PATCH path and create+patch coverage are pinned (D3, LLD › py-common module, Error model). **Casefold-only matching does not catch unicode-normalization variants** (`Ｕｎｋｎｏｗｎ` fullwidth, zero-width characters, homoglyph scripts) → finding **F-1** (minor). Input whitespace-trim before comparison is implied by the LLD test hook but not pinned as behavior → verification item V-2. |
| T-2 | Mass assignment: smuggle `status`/`id`/`href`/timestamps via create; change immutable `type`/`code` or set `status` via patch | Pydantic closed models; merge-patch allow-list | M/M | Closed payloads (`additionalProperties: false`), unknown key → 400 naming the key; create rejects `status`; patch allow-list `{name, description, attributes, status}`; `type`/`code` in patch → 400; explicit `null` → 400 | **Yes** — LLD › Contracts (schemas verified in `contracts/openapi/product-catalog.yaml`), Error model; detection order pinned (allow-list → immutable → catch-all → 404 → 409) |
| T-3 | Reactivation of a retired entry (resurrection) | state machine; guarded UPDATE | L/M | `PATCH {status:"active"}` on retired detected from the loaded row **before any update** → 409, state unchanged, no event; guarded conditional update `WHERE status='active'` makes concurrent races effect-free | **Yes** — LLD › Data model › State machine; `REFERENCE_STATUS_TRANSITIONS` pure function unit-tested |
| T-4 | Delete smuggled in (hard-delete a retired/active entry) | router dispatch; contract | L/M | **No DELETE route exists in contract or router** — retire-never-delete is structural; unmatched segment → delivered TMF 404; no delete SQL exists in the module at all | **Yes** — D2, LLD › Data model; build must confirm non-GET/POST/PATCH methods on `/referenceData` answer TMF 404/405 → verification item V-1 |
| T-5 | Duplicate `(type, code)` created under a race (two concurrent creates, different idempotency keys) | `UNIQUE(type, code)` | M/L | DB constraint is the arbiter (SQLSTATE 23505 → 409 naming the existing entry); idempotency covers same-key replays; uniqueness holds irrespective of status so a retired code can never be reused | **Yes** — LLD › Data model, OCC hot spots; contract test pair (`ACME`+`acme` both 201) pins case-sensitive uniqueness |
| T-6 | Outbox row diverges from the committed change (event without state change, or state change without event) | same-transaction outbox write | L/M | Entry INSERT / guarded UPDATE **and** the outbox row commit in the **same DSQL transaction**; zero events on every rejection path (400/403/409/503) | **Yes** — design › Events invariants; LLD › Outbox rows; integration tests assert exactly-one/zero counts |
| T-7 | Poisoned value stored that breaks a downstream consumer (stored XSS in a UI, injection into a downstream predicate/JSONata/Cedar string, enum confusion) | `code`/`name`/`description`/`attributes` charset and bounds | L/M (no consumer exists yet; writes role-gated) | Length bounds: `code` ≤ 128, `name` ≤ 256 (contract + DDL CHECK — verified). **`description` has no bound and `attributes` has no size bound; `code` has no charset constraint** → finding **F-2** (bounds, minor) and **F-3** (charset advisory, minor). Stored XSS in Studio: React escapes by default; `dangerouslySetInnerHTML` ban is a code-review check (V-4). Future consumers must treat codes as opaque, parameterized values → residual risk R-3. | **Partially** — see F-2/F-3; the poisoning defense that matters most (consumers parameterize, never concatenate) lives in the consumers' own changes and is recorded as residual risk R-3 with guidance. |

### Repudiation

| ID | Threat | Affected element | L/I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|
| R-1 | An operator denies having created/retired an entry or poisoned a code | audit fields | M/L | `created_by` = verified caller `sub` (server-derived, never caller-supplied); `created_at`/`updated_at` server-set; denial audit entries (`denied`/`failed`) on every 403/503 | **Yes** — LLD › Data model (DDL), §Security and IAM (audit mapping) |
| R-2 | A rejected change leaves no trace that was attempted | audit + error model | L/L | Rejections return TMF Errors with correlation ids; denied/failed Cedar decisions write audit entries; correlation id propagated end to end | **Yes** — Error model; design › Events (`correlationid` extension required) |

### Information disclosure

| ID | Threat | Affected element | L/I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|
| I-1 | Unauthenticated caller enumerates the registry (vendor/jeopardy vocabulary) | read routes | M/L | Reads require a valid access token; no anonymous route | **Yes** — D5 (reads auth-only); smoke "unauthenticated → 401" |
| I-2 | Entry-id enumeration / existence oracle via `/referenceData/{id}` | GET item | L/L | Unknown **and malformed (non-UUID)** ids both → 404 (delivered `uuid_or_404`, "no information leak") | **Yes** — LLD › Query shaping; Error model |
| I-3 | Secret leaks into an event payload or outbox row | OutboxWriter | L/H | `assert_no_secrets` runs on the full envelope **before** the row is written (fail closed); reference-data payloads are typed fields + `attributes`, structurally incapable of carrying credentials | **Yes** — LLD › Security and IAM › Secrets; py-common `secrets.py`/`events.py` (verified) |
| I-4 | Cross-customer data exposure via reference data | — | n/a | **Not applicable** — reference data has no customer dimension (product-catalog D8); no PM-to-customer scoping exists on this resource, so there is no cross-tenant read to leak | **Yes (by absence of surface)** — design › Decisions D5 |
| I-5 | Error messages leak internals (stack traces, SQL, policy detail) | error model | L/L | TMF-shaped errors; 500 is a "contained generic message" logged with correlation id only; 400s name the offending *value/key*, not internals | **Yes** — Error model rows (500, 404) |

### Denial of service

| ID | Threat | Affected element | L/I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|
| D-1 | Oversized `description` / `attributes` bloats a row and every subsequent read + event | table bounds, Pydantic | L/M | `code`/`name` bounded (128/256, contract + DDL). **`description` unbounded, `attributes` unbounded** → finding **F-2** (minor): add a `description` maxLength and an `attributes` serialized-size cap at the boundary | **Partially** — see F-2 |
| D-2 | Flooding creates exhausts DSQL / idempotency table | write path | L/L | Writes are role-gated (order-operations/admin only), low-volume human-driven (≪100/day); `Idempotency-Key` required on create; OCC retry bounded ≤5 | **Yes** — NFRs; D8; §8.4 bounded retry |
| D-3 | VP outage blocks mutations | Cedar path | L/M (availability) | Fail closed → 503 + audit; reads stay available; this is the accepted §8.6 posture (never a silent allow) | **Yes** — design › Risks [VP outage]; LLD › Security and IAM |
| D-4 | Hub outage delays events | outbox/sweeper | L/L | Outbox + sweeper republish (at-least-once); the 200 response is unaffected by publish failure | **Yes** — Flow 2; NFRs Availability |

### Elevation of privilege

| ID | Threat | Affected element | L/I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|
| E-1 | A caller without order-operations/admin mutates the registry | Cedar `manageReferenceData` | M/H | One fail-closed Cedar decision per mutation before any work; permit only for `roles ∋ {admin, order-operations}`; deny → 403 + audit | **Yes** — LLD › Security and IAM; smoke must show CPM-role 403 |
| E-2 | **VP misconfiguration / error grants write to a non-permitted principal (fail-open)** | `authorize` decision path | L/H | Allow-only VP; explicit ALLOW required; VP timeout/throttling/error → **503 `PolicyServiceUnavailable` + `failed` audit, never a silent allow**; `GALAXY_POLICY_FORCE_FAIL=true` pins the 503 path in tests | **Yes** — py-common `policy.py` (verified fail-closed, no retry); LLD §Security and IAM; test hook pins FORCE_FAIL → 503 |
| E-3 | A `User` principal lacking the `roles` attribute errors open or is granted | Cedar `roles.contains` | L/M | Type guard `principal is User` short-circuits the roles lookup for non-User (Client) principals and fails closed (delivered ICA-08); a User missing `roles` yields no ALLOW → deny | **Yes** — LLD › Security and IAM (ICA-08 pattern) |
| E-4 | Reserved-token list edited through the registry it governs (circular self-modification) | validator config | L/L | List is a **config constant + env override**, deliberately **not** API-maintainable and not a table | **Yes** — D3, ADR-0021 decision 3 |
| E-5 | Studio UI is the only enforcement (client-side role gate bypassed) | Studio screen | L/M | UI mirrors Cedar (hides/disables affordances from `cognito:groups`) but the **server never trusts the client**; server Cedar still decides; a 403 still renders the TMF error | **Yes** — D10, LLD › UI (galaxy-ui rule) |

## 4. Galaxy-specific checks

| Check | Result | Evidence |
|---|---|---|
| **SSRF via registry URLs** | **N/A — no surface.** No connector, no registry row, no mapping, no simulator in this change; no caller-supplied URL is ever fetched. The only outbound URL is the fixed hub publish endpoint from stack config. | design › Integration ("No caller-supplied URL is ever fetched"); proposal scope |
| **Callback spoofing (HMAC/OAuth, replay)** | **N/A — no callback surface.** No external system ever calls the platform; the only inbound edge is the authenticated REST API. Durable `wait_for_callback`: none. | LLD › DynamoDB ("Callback correlation: N/A"), §Workflows |
| **IDOR (PM sees only assigned customers)** | **N/A by design — no customer dimension.** Catalog data is unscoped (product-catalog D8); reads are intentionally open to any authenticated caller per the spec delta ("Any authenticated caller can read"). No cross-tenant object exists to enumerate. The delivered Verified Permissions path is unchanged. | specs (read scenario), D5 |
| **Prompt injection via tool outputs/documents; agent tool overreach** | **No agents or MCP tools in this change** (proposal scope). Residual: the `referenceData` operations are the future AgentCore Gateway tool surface — future agent changes must treat `code`/`name`/`description`/`attributes` as untrusted input (AGENTS.md §2.5) and side-effecting tools stay behind the `identity-access` permission model. Recorded as residual risk R-3. | design › MCP and agents |
| **Secrets in durable step results, logs or events** | No durable steps exist (zero executions). Events: `assert_no_secrets` fail-closed on the full envelope before the outbox row; no new secret anywhere (publishing reuses the existing M2M secret, runtime-resolved, in-memory only). Logs: Powertools structured logging with correlation id; no payload logging of entry contents specified beyond errors. | LLD › Security and IAM › Secrets; py-common verified |
| **Mass assignment in TMF PATCH** | Closed merge-patch allow-list `{name, description, attributes, status}`; `additionalProperties: false`; immutable `type`/`code` → 400; `null` → 400; create never accepts `status`. Detection order pinned (validity before state). | contracts (verified), LLD › State machine |
| **DLQ replay safety (idempotency)** | No plan-item DLQ. Event delivery is at-least-once via the sweeper; consumers dedupe on `eventId` (== envelope `id`); guarded conditional UPDATE makes retire-replay effect-free (no second event); create idempotency is principal-scoped (`{handler}#{principal}#{sha256(key)}`), failure-does-not-consume, with `UNIQUE(type, code)` as the cross-key backstop. | LLD › Outbox rows, §DynamoDB, OCC hot spots |

## 5. Focus-area verdicts

**F1 — Catch-all validator bypass (OM-CAT-19).**
Enforcement is correct on both paths and both fields: create validates `code` then `name` (case-insensitive,
shared `py-common` validator, step 4 of the pinned create order); patch validates the new `name` (step 3,
before load); `code` is immutable so a patch cannot introduce a reserved code. Case variants (`GENERIC`,
`n/a`) are covered by casefold; the spec scenarios (`GENERIC`, `UNKNOWN`, `Other`, `Misc`, `Various`,
`Generic`) are all rejected by the pinned rules. **Gaps found:** (a) matching is casefold-only — unicode
normalization variants (fullwidth `Ｕｎｋｎｏｗｎ`, zero-width/invisible characters, homoglyph scripts)
pass the check and get stored; (b) leading/trailing whitespace on the *input* is not explicitly pinned
(the LLD test hook mentions "whitespace trim" and env tokens are trimmed, but the comparison behavior on
untrimmed input is unspecified). Both are one-line hardening fixes in the pre-build design window →
**F-1** (minor, technical-designer) and verification item **V-2**. Likelihood is low (writers are
order-operations/admin only, and a determined operator can always store a near-synonym like "TBA" — an
accepted risk in ADR-0021), hence minor, not major.

**F2 — Cedar `manageReferenceData` gating.**
Fail-closed correctness is fully specified and matches the delivered py-common `authorize` (verified in
code): explicit ALLOW only; deny → 403 + `denied` audit; VP error/timeout → 503 `PolicyServiceUnavailable`
+ `failed` audit, no retry, never a silent allow; audit-write failure propagates as a contained 500 with
the request **staying denied** (TM-05). Misconfiguration analysis: the pinned statement requires
`principal is User` AND `roles ∋ admin|order-operations`; a Client principal short-circuits on the type
guard (ICA-08); a User missing `roles` produces no ALLOW → deny; VP is allow-only so the two stack
policies compose safely. Unauthenticated callers cannot read: `auth=auth_config()` is required-by-default
on every new handler (401 before any DB work). Build-stage smoke pins the three critical rows (order-operations
ACCEPTED, CPM denied 403, system client denied; `GALAXY_POLICY_FORCE_FAIL` → 503). **No gap.**

**F3 — Reference-data poisoning / injection.**
Bounds: `code` ≤ 128 and `name` ≤ 256 are pinned in both the contract and DDL CHECKs (verified).
**Gaps:** `description` has no maxLength (contract or DDL) and `attributes` (`additionalProperties: true`,
jsonb) has no size bound — an authenticated writer can store an arbitrarily large description/attributes
that rides every read and can be echoed into events → **F-2** (minor). `code` has no charset constraint:
a value like `<script>` or a code containing quotes/braces is storable. Stored XSS in Studio is unlikely
(React escapes by default; `dangerouslySetInnerHTML` is a code-review gate, V-4), but future consumers
(#6 vendor routing, #14 KPI predicates, orchestration milestone lookups) could embed codes in
predicates/expressions/URLs — the cheapest moment to bound the charset is **now**, before consumers
exist and before data accumulates → **F-3** (minor advisory: pin a conservative pattern such as
`^[A-Za-z0-9._-]{1,128}$` — every spec scenario code matches — or explicitly record the freedom as
accepted and require consumers to parameterize). Enum confusion is structurally prevented: the `type`
set is a fixed code-defined enum per component with a DDL CHECK backstop, and cross-component types
(e.g. `reasonCode` on service-catalog) are 400-rejected.

**F4 — Retire-never-delete integrity.**
Structural: no DELETE route in contract or router, and no delete statement in the module — a delete
cannot be smuggled even if a client sends `DELETE /referenceData/{id}` (dispatcher answers the delivered
TMF 404; V-1 adds the negative test). Reactivation is refused twice over: detected from the loaded row
before any update (→ 409) and the retirement UPDATE is guarded (`WHERE status='active'`), so a race
between two retires is effect-free and a reactivation racing into `retired` still ends 409 (OCC retry
re-evaluates). Retired codes can never be reused: `UNIQUE(type, code)` holds irrespective of status.
**No gap.**

**F5 — Event integrity.**
Forgery: the hub boundary (verified in `services/event-hub/src/event_hub/publish.py`) rejects malformed
sources, rejects type/source component mismatch, and authorizes the publishing M2M client against the
claimed `sourceComponent` — a client not bound to a component gets 403; this change adds no new
identity, so no new forgery path. Dedupe/exactly-once: `data.eventId` == envelope `id`, at-least-once
via the sweeper, consumers dedupe on `eventId`; exactly one event per accepted create/retirement, zero
on every rejection; content-only patches publish nothing; retire-replay publishes no second event
(guarded update). Envelope invariants match the delivered platform shape. **No gap.**

**F6 — Zero new IAM grants / secrets / infra.**
Consistent with the tree: DSQL grants in `infra/lib/product-catalog-stack.ts` are cluster-ARN-scoped
(`dsql:DbConnect`/`DbConnectAdmin`), so the new tables in the same database need no per-table grant;
the migration custom resource applies DDL with the existing admin grant; idempotency grants unchanged
(all five verbs); no `events:PutEvents` grant exists (publishing goes through the hub HTTP boundary);
no new stack, HTTP API, Lambda, queue, schedule or secret claimed or needed; the deployed APIs'
catch-all `{proxy+}` route means zero CDK route wiring. `cdk-nag` must stay clean with no new
acknowledgments (V-5, devops at build/deploy). **Claim accepted at design level; re-verified at code review.**

## 6. Findings

All findings are **minor** — no blocker or major. Each is a cheap pre-build design hardening; none
changes the specs (every spec scenario stays green with the fix applied).

### F-1 — Catch-all validator: normalize unicode before matching (minor)

- **Where:** design › Handlers › "Shared py-common module" (`assert_entry_values_ok`);
  `contracts/openapi/{product,service}-catalog.yaml` (`ReferenceDataCreate.code/name` descriptions).
- **Explanation:** matching is casefold-only. `Ｕｎｋｎｏｗｎ` (fullwidth), `Gen\u200beric` (zero-width
  space), and Cyrillic/Greek homoglyphs all bypass the reserved-token check and get stored — defeating
  OM-CAT-19's intent for exactly the values the rule exists to stop. Leading/trailing whitespace on the
  *input* is also not pinned as trimmed-before-compare (env tokens are trimmed; input behavior is only
  implied by a test-hook phrase).
- **Fix guidance:** in `assert_entry_values_ok`, normalize the input with `unicodedata.normalize("NFKC", …)`,
  strip whitespace **and** unicode category Cc/Cf (zero-width/Bidi controls) characters, then casefold and
  compare; pin the same normalization on the reserved list and env-override tokens. Add unit cases:
  fullwidth `ＧＥＮＥＲＩＣ`, `Gen\u200beric`, `" Generic "` (padded). Keep the stored value untouched
  (comparison-only normalization) so the case-sensitive uniqueness rule is unaffected.
- **Owner:** technical-designer (pin in design §Handlers › py-common module + test hooks);
  backend-developer implements.

### F-2 — Unbounded `description` and `attributes` (minor)

- **Where:** `contracts/openapi/{product,service}-catalog.yaml` (`ReferenceDataCreate.description`,
  `ReferenceDataUpdate.description`, `attributes`); design › Data model › Tables (DDL has no CHECK on
  `description`; `attributes` jsonb uncapped).
- **Explanation:** an authenticated writer can store an arbitrarily large `description` (no maxLength in
  contract or DDL) and an arbitrarily large/deep `attributes` jsonb. The value rides every collection read
  and can be echoed into event payloads — read amplification and event bloat at zero cost to the writer.
- **Fix guidance:** pin `description` maxLength (suggest 2000) in both contracts and a DDL CHECK
  (`char_length(description) <= 2000`, nullable); cap serialized `attributes` at the Pydantic boundary
  (suggest 16 KB) with a TMF 400 naming the field. Update the LLD create/patch validation steps and the
  Error model row.
- **Owner:** technical-designer (contract + DDL + LLD); backend-developer implements.

### F-3 — No charset constraint on `code` (minor, advisory)

- **Where:** design › Data model › Tables; contracts (`code: {minLength: 1, maxLength: 128}` — no pattern).
- **Explanation:** `code` accepts any characters. Today the blast radius is bounded (Studio renders with
  React escaping; no consumer exists), but roadmap #6/#14 will embed codes in routing keys, predicates
  and reports. Bounding the charset now — before consumers and data exist — is the cheapest mitigation
  and also shrinks the F-1 homoglyph surface.
- **Fix guidance (recommended, design-owner's call):** pin `code` pattern `^[A-Za-z0-9._-]{1,128}$`
  (every spec scenario code matches: `ACME-FIBER`, `SITE_ACCESS_DENIED`, `M-42`, `UNDERLAY_SLIP`, …) in
  contract + DDL CHECK, **or** explicitly record the freedom as accepted in ADR-0021/design and add the
  consumer obligation ("codes are opaque strings: parameterize, never concatenate, never embed raw in
  expressions/URLs") to residual risk R-3 for the #6/#14 changes. Either resolution is acceptable;
  silence is not.
- **Owner:** technical-designer (with solution-architect if recorded as an accepted risk in ADR-0021).

## 7. Residual risks

| ID | Risk | Disposition |
|---|---|---|
| R-1 | Reserved-token list is inherently incomplete ("TBA", "Unknwn" pass) | **Accepted** in ADR-0021/design Risks; env override allows tuning without a release. F-1 closes the *same-value-different-encoding* class, which is the part that is actually fixable. |
| R-2 | Reads are open to **any** authenticated caller (including M2M client tokens), exposing the internal vocabulary | **Accepted by spec** ("any authenticated caller can read"; no customer-scoping dimension, product-catalog D8). Low sensitivity: no PII, no customer data. |
| R-3 | Future consumers (#6 capability routing, #14 KPI codes, orchestration milestone lookups, future MCP/agent tools) may embed `code`/`name`/`attributes` in predicates, expressions, URLs or prompts | **Out of this change's scope** (consumers are separate changes). Obligations recorded here for the planner to carry into those changes: treat all reference-data strings as untrusted; parameterize lookups; never concatenate into JSONata/Cedar/SQL/URL strings; agents must apply §2.5 prompt-injection handling to tool outputs carrying registry values. F-3's charset pin (if adopted) shrinks this. |
| R-4 | VP outage degrades all mutations to 503 | **Accepted** (§8.6 fail-closed posture, matches every delivered component); reads stay available. |
| R-5 | At-least-once event delivery can duplicate events on the bus | **Inherent and handled**: consumers dedupe on `eventId`; the registry itself is state-idempotent (guarded update, no second event on replay). |

## 8. Build-stage verification checklist (for backend-developer / test-engineer / devops-engineer)

- **V-1 (backend/test):** `DELETE`, `PUT`, and any non-{GET,POST,PATCH} method on `/referenceData` and
  `/referenceData/{id}` must answer the delivered TMF 404/405 — add negative contract cases (Schemathesis
  negative data). No delete statement may exist anywhere in the new modules.
- **V-2 (backend/test):** confirm the validator trims and normalizes input before comparison (F-1 fix),
  on **both** code (create) and name (create + patch), with the pinned unit cases.
- **V-3 (backend/test):** outbox assertions — exactly one event per accepted create/retirement, zero on
  every rejection path, none for content-only patches; `assert_no_secrets` exercised.
- **V-4 (frontend/test):** Studio renders entry fields with React default escaping — no
  `dangerouslySetInnerHTML` anywhere on the reference-data screens; auth tokens stay in memory
  (PKCE, no `localStorage`); the 400 banner renders the server message (spec scenario).
- **V-5 (devops):** `npx cdk synth` + cdk-nag clean with **zero new acknowledgments and zero new IAM
  grants**; the two new DDL migrations run through the existing migration custom resources; smoke list
  from Migration Plan step 5 verbatim, including the three Cedar rows (order-operations 201, CPM 403,
  system client denied) and `GALAXY_POLICY_FORCE_FAIL` → 503.
- **V-6 (test):** dependency audits (`npm audit --omit=dev`, `uvx pip-audit`) at review-security stage
  (no new dependencies expected — pure additive code).

## 9. Verdict

**PASS** (minor-only). The design covers every security requirement of the spec deltas and AGENTS.md
§8.6: authN on every route, fail-closed Cedar gating with audit, closed payloads against mass assignment,
structural retire-never-delete, race-safe uniqueness, transactional outbox with forged-event defenses at
the delivered hub boundary, no SSRF/callback/agent/durable-step surface, and zero new IAM/secrets/infra
(claim verified against the tree). Three minor hardening findings (F-1 unicode normalization, F-2 field
bounds, F-3 code charset) are listed for the technical-designer to fold into the design at no cost —
none blocks planning or build; the factory may dispatch the plan stage with them attached.

```handoff
status: PASS
change: add-reference-data-management
stage: threat-model
agent: security-reviewer
summary: STRIDE threat model of the reference-data registry LLD written to factory/threat-model.md. All six focus areas verified: catch-all validator is enforced case-insensitively on code AND name at create and patch; Cedar manageReferenceData gating is fail-closed (deny→403+audit, VP error→503+audit, User-only, ICA-08 guard) with no fail-open path; retire-never-delete is structural (no DELETE route, guarded UPDATE, UNIQUE holds irrespective of status); event integrity is defended by the delivered hub boundary (source validation + per-component publish binding, verified in code) with eventId dedupe; zero new IAM grants/secrets/infra confirmed against infra/lib. Three minor hardening findings (unicode normalization in the catch-all check, unbounded description/attributes, no code charset) are listed for the technical-designer — none changes the specs.
artifacts:
  - openspec/changes/add-reference-data-management/factory/threat-model.md
issues:
  - id: threat-model-1
    severity: minor
    owner: technical-designer
    detail: "F-1: catch-all validator matches casefold-only — fullwidth/zero-width/homoglyph variants of reserved tokens (e.g. Ｕｎｋｎｏｗｎ, Gen\\u200beric) bypass OM-CAT-19; pin NFKC normalization + Cc/Cf strip + input trim in assert_entry_values_ok (design › Handlers › py-common module) with unit cases. Input whitespace-trim behavior is currently only implied by a test hook."
  - id: threat-model-2
    severity: minor
    owner: technical-designer
    detail: "F-2: description has no maxLength (contract or DDL CHECK) and attributes jsonb has no size bound — read/event amplification vector; pin description ≤ 2000 and a serialized-attributes cap (~16 KB) at the Pydantic boundary in both contracts + LLD."
  - id: threat-model-3
    severity: minor
    owner: technical-designer
    detail: "F-3 (advisory): code has no charset constraint — pin ^[A-Za-z0-9._-]{1,128}$ (all spec scenario codes match) or record the freedom as accepted in ADR-0021 and carry the 'codes are opaque/parameterized' obligation into roadmap #6/#14 changes (residual risk R-3)."
questions: []
next: factory
```
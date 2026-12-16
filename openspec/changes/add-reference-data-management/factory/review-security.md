# Security review: add-reference-data-management

> **Stage:** review-security (security-reviewer, after test PASS). **Baseline:** AGENTS.md §7/§8.6
> and `factory/threat-model.md` (verdict PASS, minor-only, F-1/F-2/F-3 folded into the build).
> **Inputs:** build commit `0893e33d`, contract fix `0e4edb50`, re-test `c80a0ae9`;
> `factory/test-report.md` (PASS); `factory/threat-model.md`; contracts
> `openapi/{product,service}-catalog.yaml` (referenceData surfaces); design.md.
> **Scope:** the whole change (backend build + contracts + tests; no frontend and no infra
> landed yet — see Deferred).

## Verdict

**PASS** — no blocker, major or minor findings. Every threat-model mitigation is verified in
the delivered code (table below). The three threat-model hardening findings (F-1 unicode
normalization, F-2 field bounds, F-3 code charset) are all **implemented and tested**, not
just documented. Dependency audits re-run at this stage are clean. Three observations
(non-findings) are recorded under §Observations.

## Files reviewed

| File | Role |
|---|---|
| `packages/py-common/src/galaxy_common/reference_data.py` | shared catch-all validator + status state machine (F-1) |
| `services/product-catalog/src/product_catalog/reference_data.py` | product-catalog registry handlers |
| `services/service-catalog/src/service_catalog/reference_data.py` | service-catalog mirror (verified by normalized diff — faithful, type set + cross-component type rejection differ as designed) |
| `services/{product,service}-catalog/src/{product,service}_catalog/router.py` | referenceData dispatch (no DELETE route) |
| `services/{product,service}-catalog/src/{product,service}_catalog/events.py` | ReferenceDataStateChangeEvent spec + outbox write/publish |
| `services/product-catalog/migrations/0008–0010`, `services/service-catalog/migrations/0022–0024` | DDL |
| `contracts/openapi/{product,service}-catalog.yaml` | referenceData operations + schemas |
| `packages/py-common/src/galaxy_common/{policy,events,idempotency,handler,secrets}.py` | delivered platform internals the change relies on (re-verified) |
| tests: `packages/py-common/tests/test_reference_data.py`, `services/*/tests/test_*_reference_data.py`, `tests/integration/test_reference_data_local.py`, `tests/contract/*`, `tests/e2e/reference-data.spec.ts` | independence + secret hygiene |

## Focus-area verdicts (the handoff's risk surface)

### 1. Cedar authorization on the reference-data surfaces — VERIFIED

- Every mutation (create, patch — both catalogs) calls the delivered
  `galaxy_common.policy.authorize(action="manageReferenceData", resource="ReferenceData")`
  **before any work** (`reference_data.py` `_authorize()`; create calls it first, patch calls
  it before the load). Reads make no Cedar call (design D5, auth-only) — matches the spec.
- Fail-closed posture verified in the delivered `policy.py`: explicit ALLOW only; deny →
  **403 + `denied` audit**; VP timeout/throttling/error → **503 `PolicyServiceUnavailable` +
  `failed` audit, no retry, never a silent allow**; audit-write failure propagates as a
  contained 500 with the request **staying denied** (TM-05). `GALAXY_POLICY_FORCE_FAIL`
  pins the 503 path (integration test `policy_force_fail__every_mutation_503_fail_closed`).
- M2M clients cannot mutate: the pinned Cedar statement (design › Security and IAM) requires
  `principal is User` + `roles ∋ admin|order-operations`; a Client principal has no `roles`
  and short-circuits the type guard (ICA-08) → deny. The delivered `authorize` sends
  `entityType: Client` with no entities for client callers — no error-open path.
- The two additive Cedar policies (`productCatalogManageReferenceData`,
  `serviceCatalogManageReferenceData`) are **task 5.1, pending at the deploy stage** — until
  they land, a mutation finds no permit in the allow-only store → DENY → 403. The interim
  posture is fail-closed (safe); see Observation O-1.

### 2. No-catch-all enforcement (F-1/F-2/F-3) — VERIFIED at the boundary, not just documented

- **Enforcement point:** `assert_entry_values_ok(code, name)` runs inside both create
  handlers (after the closed-model parse and the fixed-type check, before any DB work);
  the patch path runs `assert_value_ok("name", …)` on the new name before anything is
  stored. `code` is immutable, so a patch cannot introduce a reserved code.
- **F-1 normalization implemented** (`reference_data.py::_normalize_for_comparison`):
  NFKC → strip unicode Cc/Cf (zero-width, bidi controls, soft hyphen) → trim → casefold,
  **comparison-only** (stored values untouched, so case-sensitive `UNIQUE(type, code)` is
  unaffected). Unit tests pin the exact threat-model cases: fullwidth `Ｕｎｋｎｏｗｎ` /
  `ＧＥＮＥＲＩＣ`, `Gen\u200beric`, `\u200bGeneric`, `" Generic "`, `"\tGeneric\n"`,
  fullwidth `ｎ／ａ`, plus env-override tokens normalized identically.
- **Out-of-bounds / oversized / invalid-charset values cannot bypass:** `code` is bounded
  1–128 and pinned to `^[A-Za-z0-9._-]{1,128}$` at **three** layers (contract pattern,
  Pydantic `Field(pattern=…)`, DDL CHECK); `name` 1–256 (contract + Pydantic + DDL CHECK);
  `description` ≤ 2000 (contract + Pydantic + DDL CHECK, F-2); serialized `attributes`
  capped at 16384 bytes at the Pydantic boundary (F-2). All rejections are TMF 400 naming
  the field; nothing is stored and no event is published on any rejection path
  (integration `outbox_zero_events_on_every_rejection`).
- Reserved list is a frozen module constant + env override read per call — **not
  API-maintainable** (E-4); malformed override entries are ignored, never fatal.

### 3. Closed models / mass assignment — VERIFIED

- `ReferenceDataCreate` and `ReferenceDataUpdate` are `extra="forbid"`; contracts carry
  `additionalProperties: false` in both files. Unknown keys (including `status`/`id`/`href`/
  `createdAt`/`updatedAt` on create) → 400 naming the key (`_validation_error` maps
  `extra_forbidden`).
- Patch allow-list is `{name, description, attributes, status}`; explicit `null` values are
  rejected before model validation (400 naming the key); `type`/`code` in a patch → 400 with
  the dedicated immutable message. Detection order matches the design (validity before state).

### 4. Immutable code/type — VERIFIED

- A patch carrying `type` or `code` is rejected (400) before any load. The only UPDATE
  statements in either module are `_RETIRE_ENTRY` (`SET status='retired' … WHERE status='active'`)
  and `_UPDATE_CONTENT` (`SET name, description, attributes`) — **neither can touch `code` or
  `type`**; there is no other write path. Contract tests pin `patching_code_or_type_refused`.

### 5. SQL injection — VERIFIED

- Every statement is a fixed literal with `%s` placeholders; the f-strings interpolate only
  module constants (column list, table name) — never request data. Collection filters are
  fixed condition literals (`type = %s`, `status = %s`) AND-combined in a fixed order;
  `fields=` is a **post-query projection** and never reaches SQL text. Migrations are pure
  DDL. No `eval`/`exec`/`print` anywhere in the new modules (grep clean).

### 6. Idempotency + uniqueness (TOCTOU) — VERIFIED

- Create: `IdempotencySpec(required=True)` (missing key → 400 `MissingIdempotencyKey`),
  principal-scoped effective key `{handler}#{principal}#{sha256(key)}` (delivered
  `build_effective_key`; the principal is the verified caller's `sub`, never a header),
  failure-does-not-consume, replay returns the original result (contract + integration tests).
- Cross-key races: the DB `UNIQUE (type, code)` constraint is the arbiter — `23505` →
  reload → 409 naming the existing entry. No read-then-write TOCTOU exists on the create
  path. Uniqueness is case-sensitive (Postgres/DSQL text comparison; contract tests pin
  `ACME` + `acme` both 201) and holds irrespective of status (a retired code can never be
  reused). Retirement is a guarded conditional UPDATE (`WHERE status='active'`), so a
  concurrent double-retire is effect-free with no second event; reactivation is refused
  twice over (409 from `next_status` before any update + the guard).

### 7. Events — VERIFIED

- Payload is exactly `{id, type, code, name, status}` — **no `description`, no `attributes`,
  no `created_by`**; structurally incapable of carrying credentials or PII.
- `assert_no_secrets` runs inside `OutboxWriter.write` **before** the outbox row (fail
  closed; `events.py:315`), exercised by the integration test with an AWS-doc example key
  (`AKIAIOSFODNN7EXAMPLE` — not a real secret).
- Transactional outbox: INSERT/guarded UPDATE + outbox row commit in the same DSQL
  transaction; exactly one event per accepted create/retirement, zero on every rejection,
  none for content-only patches (integration `outbox_exactly_one_per_accepted_change` /
  `outbox_zero_events_on_every_rejection` / `outbox_content_edit_publishes_nothing`).
- Publish is after commit and never raises (sweeper recovers; the response is unaffected).
- Forgery: the hub publish boundary (delivered, unchanged) validates source shape,
  type/source consistency and the per-component M2M publish binding; this change adds no
  new identity.

### 8. AGENTS.md §8.6 — VERIFIED

- **AuthN on every route:** all three `tmf_handler`s per catalog carry `auth=auth_config()`
  (required-by-default); reads and writes alike → 401 TMF Error before any DB work
  (contract `unauthenticated_caller_401_every_route`). Unmatched routes answer the delivered
  TMF 404 (they address no protected data — the delivered pattern).
- **Input validation at every boundary:** body must be a JSON object (delivered
  `parse_request` → generic 400 otherwise); Pydantic closed models; enum filters validated
  (invalid `type`/`status` filter → 400, no silent no-filter); `fields=` allow-list;
  paging bounds; `X-Correlation-Id` bound (delivered router TM-03).
- **Parameterized SQL only** (§5 above). **No `eval`/`exec`.** JSON deserialization is
  `json.loads` with a dict-shape check; no YAML/pickle/JSONata anywhere in the change.
- **Secrets:** `git grep` for `(api[_-]?key|secret|password|token)\s*[:=]` over all changed
  source, migration and test files is **clean**; the only secret-shaped literal in the tree
  is the AWS documentation example key in the `assert_no_secrets` test. No new secret, no
  new IAM grant, no CDK change in this change's commits (verified: `0893e33d`/`0e4edb50`
  touch no `infra/` file).
- **Dependency audits (re-run at this stage):** `npm audit --omit=dev` → **0 vulnerabilities**;
  `uvx pip-audit` (workspace lockfile) → **No known vulnerabilities found**.
- **cdk-nag:** no infra change to synth — verification is deferred to the deploy stage
  (task 5.1/8.1, threat-model V-5). See Observation O-1.
- **Frontend:** no UI code exists yet (`apps/studio` tasks 4.1/4.2 pending); the gated e2e
  spec takes credentials from env vars only (`GALAXY_E2E_USERNAME/PASSWORD`) and contains no
  hardcoded secret. V-4 (no `dangerouslySetInnerHTML`, tokens in memory) is deferred to the
  frontend review when Studio lands. See Observation O-2.
- **Agents/MCP:** none in this change (proposal scope). R-3 obligation (future consumers
  treat registry strings as untrusted) is recorded in tasks.md §Carry-forward.

## Threat-model mitigations verified

| TM item | Verified in code? | Evidence |
|---|---|---|
| S-1 unauthenticated → 401 on every route | **Yes** | `auth=auth_config()` on all 6 handlers; contract 401 test |
| S-2 M2M client cannot mutate | **Yes** | `principal is User` Cedar guard (design) + delivered `authorize` Client path; deploy smoke row pending (task 8.2) |
| S-3 forged event | **Yes** | delivered hub boundary unchanged; no new publish identity |
| S-4 JWT replay | **Yes** | delivered auth unchanged |
| T-1 catch-all bypass (case/unicode/patch) | **Yes** | F-1 normalization + unit/contract/integration pins |
| T-2 mass assignment | **Yes** | `extra="forbid"` + `additionalProperties: false` + allow-list + null rejection |
| T-3 reactivation | **Yes** | `next_status` 409 + guarded UPDATE |
| T-4 delete smuggled | **Yes** | no DELETE route in either router; no DELETE statement in either module; `item_business` dispatches GET/PATCH only |
| T-5 duplicate race | **Yes** | `UNIQUE(type, code)` arbiter, 23505 → 409 |
| T-6 outbox divergence | **Yes** | same-transaction write; zero events on every rejection |
| T-7 poisoning | **Yes (bounded)** | F-2 bounds + F-3 charset at contract/Pydantic/DDL; R-3 consumer obligation carried |
| R-1/R-2 repudiation | **Yes** | `created_by` = verified `sub`; deny/fail audit entries; correlation ids |
| I-1..I-5 disclosure | **Yes** | reads auth-only; malformed id → 404; `assert_no_secrets`; no customer dimension; contained 500s |
| D-1..D-4 DoS | **Yes** | bounds; role-gated writes; VP outage → 503 (accepted posture); outbox recovery |
| E-1..E-5 elevation | **Yes** | one fail-closed decision per mutation; FORCE_FAIL → 503; ICA-08; frozen reserved list; UI mirrors, server decides |
| F-1/F-2/F-3 (threat-model findings) | **Yes — implemented** | see §2 above |
| V-1/V-2/V-3/V-6 | **Yes** | negative method tests; normalization tests; outbox tests; audits re-run clean |
| V-4 (frontend) / V-5 (cdk-nag) | **Deferred** | no frontend/infra code in this change yet (O-1/O-2) |

## Observations (not findings — no action required from any owner)

- **O-1 (deploy-stage dependency):** the two additive Cedar policies (task 5.1) are not in
  `infra/` yet. Until they deploy, every mutation answers 403 (allow-only store, no permit)
  — fail-closed, which is the correct interim posture. The deploy stage must land 5.1 before
  the task-8.2 smoke (order-operations 201 row), and cdk-nag must stay clean with zero new
  acknowledgments (V-5). Recorded here so the factory does not read the current 403s as a
  defect.
- **O-2 (sequencing):** tasks 4.1/4.2 (Studio screen) are pending; V-4 (React escaping, no
  `dangerouslySetInnerHTML`, tokens in memory, server 400 rendered in the error banner) moves
  to the frontend review when `apps/studio` lands. The gated e2e spec is secret-free.
- **O-3 (routing quirk, cosmetic):** both routers match `referenceData` as *any* path
  segment, so a hypothetical `/productSpecification/referenceData` path would dispatch to
  the referenceData handler (and vice versa for the reverse order). Both families are
  authenticated resources behind the same API, so there is no auth bypass or data exposure —
  noted only because the delivered routers use the same first-segment-match pattern.

## Board

- **m-1863** (test-engineer review-request, addressed to code-reviewer + security-reviewer):
  answered in-thread — security review of the test artifacts done (independence confirmed:
  tests written by test-engineer, production code untouched; no hardcoded secrets; the
  secret-shaped literal is the AWS doc example key; e2e credentials via env vars). No
  security findings raised.

```handoff
status: PASS
change: add-reference-data-management
stage: review-security
agent: security-reviewer
summary: Security review of the reference-data implementation PASSes with zero findings (blocker/major/minor). All eight handoff focus areas verified in the delivered code: fail-closed Cedar manageReferenceData gating (deny→403+audit, VP error→503+audit, User-only ICA-08, authorize-before-work), the catch-all validator enforced at the boundary with the F-1 NFKC/Cc-Cf/trim/casefold normalization (comparison-only), closed extra=forbid models against mass assignment, immutable code/type (no UPDATE path touches them), parameterized-SQL-only, DB-arbitrated uniqueness with principal-scoped idempotency (no TOCTOU), secret-free transactional outbox with assert_no_secrets fail-closed, and clean dependency audits (npm audit + pip-audit re-run). Threat-model F-1/F-2/F-3 are implemented and tested, not just documented. Cedar policies (task 5.1) and the Studio screen (4.1/4.2) are pending by design — interim posture is fail-closed; V-4/V-5 deferred to the frontend/deploy stages.
artifacts:
  - openspec/changes/add-reference-data-management/factory/review-security.md
issues: []
questions: []
next: factory
```
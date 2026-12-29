# Security review: add-archetype-registry (code stage)

- **Stage:** review-security · **Reviewer:** security-reviewer · **Date:** 2026-12-28
- **Mode:** code — reviewed the delivered implementation in this checkout
  (`change/add-archetype-registry`, base `03f81517` = merge of `main` into the
  feature branch; feature commit `9ef50409`, working tree) against
  `openspec/changes/add-archetype-registry/factory/threat-model.md` (PASS, re-run
  cycle 1 — F-1…F-4 closed, residuals R-1…R-10 accepted), `design.md`
  (Security and IAM, Configuration, Error model, Integration, Concurrency),
  `specs/{product-catalog,service-catalog,fulfillment-patterns}/spec.md`,
  `contracts/openapi/{product-catalog,service-catalog}.yaml`,
  `contracts/asyncapi/service-catalog.yaml`, ADR-0034/0035, and AGENTS.md
  §7/§8.4/§8.6.
- **Implementation digest (verified before and after review, equals assigned):**
  `239ed07ec64f545f6d3736d3e5e801d9467929389ee3cda84ad72cfd6fc5cc4d`
- **Test receipt (`testRun`):** `14530967-7c64-4019-bd97-c0abc9bb6e2b:1`
  (validation receipt `d77ae105-c8c5-4f1f-adc3-ec3e51de9de1:1`)
- **Prior security reviews:** the same change passed at digest `e20aabd9…`
  (2026-12-27) and at digest `aee2fc8c…` (2026-12-28, after tasks 10.1/10.2).
  This review re-verifies the whole change on the **merged** digest
  `239ed07e…` after the coordinator merged `main` into the branch.
- **Verdict: PASS** — no blocker, no major, no open security finding. Three minor
  advisory items (all non-exploitable; owner `backend-developer` /
  `devops-engineer`, advisory only) and observations are recorded below. Every
  required mitigation of the threat model is verified **in the delivered code**,
  not only in tests. The four earlier threat-model findings (F-1 major,
  F-2/F-3/F-4 minor) are closed and their fixes are present in the code;
  residuals R-1…R-10 remain accepted.

## 0. Delta since the prior security review (merge of `main`)

Since the prior review at digest `aee2fc8c…`, the coordinator merged `main` into
the feature branch (`03f81517`, taking in feature commit `9ef50409` and the
`main` commits — `perf: speed up build, deploy and runtime`, roadmap `Writes`
for rows 1/3/6, factory tooling). The implementation digest moved from
`aee2fc8c…` to `239ed07e…`.

**What the merge changed (98 files between `9ef50409` and `03f81517`):**

| Area | Change | Security effect |
|---|---|---|
| `services/service-catalog`, `services/product-catalog` **production source** | **None** — the merge touched only their `tests/conftest.py` (session-scoped moto backend for test speed) and `services/service-catalog/tests/test_concurrency.py` (moto fixture) | None; test-only |
| `services/*/src` (other components), `simulators/cpq/src` | `main`'s perf changes (thread-pooled independent catalog/health reads; M2M token lock; capture-transport API-key TTL cache) | Outside this change's components and threat-model boundary; no new network surface or credential handling change observed |
| `infra/lib/constructs/galaxy-python-function.ts` | Bundling perf: persistent requirements export cache, source-copy excludes (`__pycache__`, `.venv`, etc.) | No IAM role, policy, environment, secret, log-retention or runtime change; the change's stacks (`service-catalog-stack.ts`, `product-catalog-stack.ts`, `identity-stack.ts`) are **unchanged** by the merge (verified by file list) |
| `infra/{cdk.json,jest.config.js,eslint.config.mjs,tsconfig.json}`, `.factory/*` | Tooling/config (tsx import mode, jest ignore cdk.out, lint ignores, `isolatedModules`, `autoApprove` per AGENTS §8.8) | Build/test/factory-tooling only; `autoApprove` is the director's Git-write gate change, not an application permission or access-control change |
| `scripts/{merge-cdk-outputs,smoke-test,smoke_notifications_deploy,workspace-tasks}.*`, `docs/**`, `.opencode/**`, `AGENTS.md` | `main` tooling/docs/roadmap and factory prompts | No secrets or host literals added in these diffs (grep for secret/URL patterns on the `main` script diffs is clean) |
| `tests/security/test_orchestration_security.py` | `main`'s test adjustment (unrelated component) | None |

**What did not change in the merge:** all `contracts/**`; all
`services/service-catalog/src/**`, `services/product-catalog/src/**`,
`packages/py-common/src/**`, `packages/fulfillment-dsl/**`; all new migrations
and the migration-lambda mirrors; the change's Cedar policies and IAM grants.
The two task-10.1/10.2 files are byte-identical to the prior review (sha256
`6f4f5d76…` for `scripts/smoke_archetype_registry.py`; `git diff 03f81517`
shows no change to either file). The refreshed `factory/test-report.md` records
the new digest/run and the same results; working-tree delta vs `03f81517` is
only factory/agent prompt files plus `factory/log.md` and
`factory/test-report.md`.

**Fresh verification on the merged digest `239ed07e…`** (all identical to the
prior review): service-catalog 1228 passed, product-catalog 572 passed,
py-common 439 passed, security 51 passed, local integration 71 passed,
service-catalog registry/concurrency 265 and seed/migration/events/router/
patterns/guards 293 passed, product-catalog client/domain 238 and
migrations/seed/specs/promotions 173 passed, infra full suite 32 suites / 653
tests passed, migration lambda suites 16 + 16 passed, `npx cdk synth` exit 0
with cdk-nag active, `uvx pip-audit` clean, `npm audit --omit=dev` 0
vulnerabilities, secret grep clean, smoke script `py_compile` OK and
`--list-checks` exit 0 (12 checks), `npx openspec validate
add-archetype-registry --strict` valid, no open board threads for this run.

### 0.1 Task-10.2 operator smoke script — re-verified on the merged digest

- **No embedded secrets or host literals.** Grep for `AKIA`, `arn:aws`,
  `https?://`, `BEGIN … PRIVATE KEY`, `api_key=`, `token=`/`password=` values
  is clean. The only secret-adjacent constant is the **secret name**
  `galaxy/dev/identity/admin-user-password` (Secrets Manager reference, read at
  run time via `get_secret_value`); endpoints/ids come from
  `infra/cdk-outputs.dev.json`; the only host-like literals are `us-east-2`
  and the Cognito email attribute domain `galaxy-dev.example` (not a request
  target).
- **Secrets handling.** Admin password from Secrets Manager is passed only to
  `cognito_auth.sign_in` and never printed; throwaway `serviceDesigner` /
  `catalogManager` users get `secrets.choice`-generated 20-character passwords
  and are deleted best-effort in `finally`; access tokens are local variables
  never printed; `http()` prints only catalog/TMF API responses;
  `cognito_auth.SignInError` carries the Cognito error message only (no
  password). `urllib.request` default TLS verification, 60 s timeout, no
  user-supplied URL.
- **Not invoked by any automated test.** `git grep` over `tests/`, `services/`,
  `packages/`, `infra/`, `scripts/`, `package.json` finds no reference outside
  the script's own docstring; no `test_` name; runs only under
  `if __name__ == "__main__"`. Board/runbook/tasks mentions only.
- **Offline checks pass on the merged tree.** `python3 -m py_compile
  scripts/smoke_archetype_registry.py` → OK; `--list-checks` → exit 0, 12
  checks C01–C12 covering the design deploy smoke sequence.
- **Code-reviewer advisories on this file (non-blocking, referenced):** RC-7
  (m-3981): the script does not apply the `https` + `*.execute-api.us-east-2.amazonaws.com`
  allowlist that `scripts/smoke-catalog-promotion.py` applies before sending
  bearer tokens. Low risk (endpoints read from the operator's locally trusted
  outputs file; the script is operator-run, not deployed, and takes no
  user-supplied URL); advisory, consistent with SEC-A3. RC-8 (m-3978,
  `MessageAction='SUPPRESS'`), RC-10 (m-3977, ruff formatting) are style nits.

### 0.2 Task-10.1 release runbook — re-verified (unchanged)

`docs/runbooks/archetype-registry-release.md` is documentation-only and
human-gated: automated deployment disabled (`stages.deploy = false`, AGENTS
§4.4), no agent runs `cdk deploy`/`cdk destroy`/mutating AWS commands, every
deploy is an approval point, unchanged deploy order `ProductCatalog →
ServiceCatalog` ending in `dev`, local verification gate, synth assertions (one
exact-ARN `ssm:GetParameter`, no runtime `ssm:PutParameter`, one SSM `String`
parameter, exact Cedar policy, Identity schema entry, no new
stack/Lambda/HTTP API/SQS/secret/DynamoDB), authorization matrix, V-5/V-6 rows,
additive rollback notes and the human cleanup decision. No secrets, real
account ids or live endpoints embedded; it correctly records the pre-existing
`Galaxy-dev-ProjectManagement` `DocumentPolicySeedFunction` `ssm:PutParameter`
as the only app-wide one (unchanged, outside this change).

## 1. Verdict rationale

The security weight of this change is integrity of the catalog governance
vocabulary (archetype/modifier definitions, product-specification declarations,
pattern reservation/retirement guards), the new reverse cross-catalog edge
(`product-catalog` → `service-catalog` via an SSM-resolved URL forwarding the
caller's own token), and fail-closed authorization/availability. No customer,
order, payment, PII, agent or UI surface exists. The task-10.x files add no
attack surface (documentation + operator-invoked, non-deployed smoke script),
and the `main` merge does not touch this change's production source, contracts,
migrations, Cedar policies or IAM.

Verified in the delivered code: authentication required-by-default on every new
and changed route (`tmf_handler(..., auth=auth_config())`), fail-closed Cedar
`manageArchetypeRegistry` on every registry mutation (User-only permit, admin
or serviceDesigner; VP outage → 503), authentication-only reads by spec, no
DELETE route or SQL for definition rows, closed Pydantic payloads (mass
assignment blocked), parameterized SQL only with fixed literals, the shared
guard-row write-skew serializer (F-1) inside the OCC-retried transaction body,
bounded fail-closed cross-catalog clients (1 s / 3 s / 1 MiB, no redirects,
header sanitisation, token never logged/echoed), the pinned SSM endpoint
allowlist (F-4), collection-exhaustion fail-closed guard reads (F-2), the
modifier domain-edit local guard (F-3), no new secret/identity/stack/queue, and
`assert_no_secrets` before every audit and outbox write.

## 2. Threat-model finding fixes verified in code (F-1…F-4)

| Finding | Fix claimed | Verified in delivered code? | Where |
|---|---|---|---|
| **F-1 (major, closed)** — local cross-row invariants not serialized; DSQL snapshot write-skew | `service_catalog_registry_guard` row (migration 0066), const key `archetype-registry`, upserted first inside every archetype/modifier write transaction and the `published → retired` pattern transaction; validation re-run inside the OCC-retried body | **yes** | Migration `0066_service_catalog_registry_guard.sql`; `registry_repository.py:75-93` (`_UPSERT_REGISTRY_GUARD` fixed literal, key bound); `archetypes.py:606-608` (create) and `:736-738` (patch) upsert first, then reload + `validate_archetype_candidate` inside `work`; `modifiers.py:672` (create) and `:749` (`_patch_work`) upsert first + local guards re-evaluated inside; `patterns.py:303-306` upserts on `target == "retired"` before the guard checks; concurrency tests (`test_registry_concurrency.py`, 13 tests incl. mutation check `test_v1_d_mutation_check_suppressing_guard_upsert_breaks_the_invariant` and `test_v1_f_occ_conflict_on_every_attempt_is_503_with_no_outbox_row`) pass |
| **F-2 (minor advisory, closed)** — guard collection read truncation not fail-closed | `list_active_product_specs` requires present/consistent `X-Total-Count`/`X-Result-Count`, returns only when `remaining == 0`, else 503 naming product-catalog | **yes** | `product_catalog_client.py:238-285` (page cap `_MAX_PAGES=10`, `remaining == 0` return, `inconsistent collection paging` / `collection not exhausted` → `_unavailable` → 503); `archetypes.py:328-353` / `modifiers.py:542-571` propagate as 503 and write nothing; `test_archetype_registry_fail_closed_local.py` page-cap/deadline/inconsistent-header tests pass |
| **F-3 (minor advisory, closed)** — modifier domain edit leaves active archetype variant condition referencing a disallowed value | On enumerated `allowedValues` edit, evaluate every active archetype's variant conditions against the candidate; any removed value in use → 409 naming the archetype | **yes** | `registry_repository.py:641-645,731-756` (`active_archetype_conditions_for_modifier`, jsonb decoded in memory, never in SQL); `registry_validation.py:762-789` (`validate_modifier_allowed_values_edit`); `modifiers.py:766-771` runs it inside `_patch_work`; `test_f3_modifier_domain_edit_guard_rejects_removal_naming_archetype` and the integration F-3 test pass (409 naming archetype, state unchanged, no audit/outbox/event) |
| **F-4 (minor advisory, closed)** — SSM-resolved URL is the destination for the forwarded caller token; pin host allowlist and parameter write least privilege | URL validated against the deployment-fixed allowlist before use/cache (rejected URL never cached); only CloudFormation writes the parameter; no runtime role holds `ssm:PutParameter` | **yes** | `product_catalog/service_catalog_client.py:143-173` (`https` only; rejects whitespace/control/`?#@\`; no userinfo; port absent or 443; host `_ALLOWED_HOST = [a-z0-9]+\.execute-api\.us-east-2\.amazonaws\.com` fullmatch; path exact `BASE_PATH`), `_resolve_endpoint:190-219` validates before caching (`_VALIDATED_ENDPOINT`) and raises 503 before any outbound call; `infra/lib/product-catalog-stack.ts` adds one `ssm:GetParameter` on the exact parameter ARN, no wildcard, no `ssm:*`; `infra/lib/service-catalog-stack.ts:453-459` creates the `StringParameter` (no SSM grant on any runtime role); `infra/test/{product,service}-catalog-stack.test.ts` assert no stack role policy contains `ssm:PutParameter` (653/653 full infra suite pass); out-of-allowlist/SSM-failure tests pass |

## 3. Build verification checklist V-1…V-8 (checked against code and fresh runs on the merged digest)

| Item | Evidence verified | Result |
|---|---|---|
| **V-1 (F-1 guard serialization)** | Guard upsert is the first statement of every archetype/modifier write transaction and the pattern-retirement transaction (`archetypes.py:606,736`; `modifiers.py:672,749`; `patterns.py:303-306`); validation runs after the upsert inside `db.transaction(work, ...)`; `test_registry_concurrency.py` 13 tests pass (two creates → one 201/one 400; pattern retire vs create; modifier retirement/domain edit vs archetype create/edit; mutation check; invariant reads; OCC exhaustion → 503 no outbox) | PASS |
| **V-2 (negative routes, no definition DELETE)** | `router.py:121-134` registers `/archetype[/{id}]` and `/modifier[/{id}]` GET/POST/PATCH only, `archetypeResolution` GET only; any other method/shape → `_match` None → TMF 404; no DELETE SQL for definition rows (`registry_repository.py` only `DELETE FROM service_catalog_archetype_variant` same-transaction replace; AST test `test_registry_repository_sql_is_parameterized_and_has_no_fstring_sql`); security + integration negative-route tests pass | PASS |
| **V-3 (fail-closed matrix)** | `tests/integration/test_archetype_registry_fail_closed_local.py` (50 tests) passes: guard routes × timeout/transport/5xx/401/403/302/malformed/oversize/inconsistent headers/empty page/page cap/deadline; resolution failures; product-catalog declaration create against SSM failure, missing/empty, 8 out-of-allowlist URLs, redirect, header injection, malformed/oversize, second-call failures; patch/transition/rollback failures; OCC exhausted; legacy rows — each asserting 503 naming the peer, state unchanged, no audit, no outbox, no event | PASS |
| **V-4 (backfill parity, seed declarations, legacy guard)** | `test_product_catalog_migrations.py`/`test_product_catalog_seed.py` pass: 0030–0033 in order, idempotent backfill of exactly the seed rows, parity with `seed_ids()`/`seed_declarations`, async index on `archetype_code` only; legacy rows read without a declaration and guards ignore a declaration-less active row (`validate_active_declarations`: `if not archetype_code and not declarations: continue`); `if archetype is not None` in `spec_to_resource` | PASS |
| **V-5 (Cedar rows)** | `infra/lib/service-catalog-stack.ts:209-218` exact `manageArchetypeRegistry` permit (User-only, admin or serviceDesigner); `infra/lib/identity-stack.ts` adds the action/reference resource type (`AppliesTo principalTypes: ['User']`, no permit); infra tests assert the exact statements, no forbid on this action, catalogManager absent from the action (653/653 pass). Python: fail-closed deny 403; `GALAXY_POLICY_FORCE_FAIL=true` → 503 on every mutation with reads 200 (`test_f_registry_policy_force_fail_503_on_every_mutation_and_reads_up` passes); missing token → 401; the runbook records the deploy-smoke role matrix and the operator smoke C08/C11 rows | PASS (local); live deploy smoke row remains human-gated |
| **V-6 (devops infra)** | `npx cdk synth Galaxy-dev-ServiceCatalog Galaxy-dev-ProductCatalog Galaxy-dev-Identity -c env=dev` **exit 0** on the merged tree with cdk-nag `AwsSolutionsChecks` registered (no nag errors); full infra suite 32 suites / 653 tests pass; migration lambda suites 16 + 16 pass; one new exact-ARN `ssm:GetParameter` on product-catalog; no `ssm:PutParameter` in either catalog stack (grep + stack tests; the only app-wide `ssm:PutParameter` is the pre-existing `ProjectManagement` `DocumentPolicySeedFunction`, unchanged, outside this change); SSM parameter created by ServiceCatalogStack; no new secret/audience/stack/function/queue. Task 10.1 runbook and task 10.2 smoke script verified offline (`py_compile` OK, `--list-checks` C01–C12 exit 0, no embedded endpoints/secrets, not invoked by any automated test). The merged `galaxy-python-function.ts` bundling change adds no IAM/env/secret change and does not alter the change's stacks. No deployment or AWS mutation run (human gate) | PASS (synth/local/offline) |
| **V-7 (outbox/event assertions)** | `events.py:280-402`: `ArchetypeStateChangeEvent`/`ModifierStateChangeEvent` payload only `id`/`code`/`name?`/`status`, `order_id=None`, outbox written via `OutboxWriter.write` (`assert_no_secrets` at `events.py:315`); write only on create/retirement; content edits/rejections/resolutions/negative routes publish nothing (`test_service_catalog_events.py`, contract event tests, `test_f_registry_secret_shaped_value_fails_closed_before_audit_or_outbox`); correlation forwarded to peer reads | PASS |
| **V-8 (cross-client security)** | `tests/security/test_archetype_registry_security.py` (28) + `tests/security/test_service_catalog_security.py` (4 new) pass: 1 s/3 s/1 MiB constants and connect-timeout propagation; 302 not followed (one connection, Location never requested/echoed, `__cause__`/`__context__` None); oversize fails closed before parse; CR/LF/NUL header refusal before any outbound call (both clients); token absent from logs/errors/exception args; error mapping to 503 `UpstreamUnavailable` naming the peer with status class only, no upstream body/headers; archetype code pattern validated before endpoint resolution/URL construction and URL-encoded; `fields=` absent from the repository module; AST + binding-spy proof that SQL is fixed literals with `%s` params and no definition DELETE; F-3 guard through the real handler | PASS |
| **V-9 (review-security inputs)** | `uvx pip-audit` → *No known vulnerabilities found*; `npm audit --omit=dev` → *found 0 vulnerabilities*; secret grep over `services/*/src`, `infra/lib`, `packages/py-common/src`, `scripts/smoke_archetype_registry.py` → only pre-existing ARN/secret-name references and comments, no credential values; no new third-party dependency (stdlib `http.client`); no open thread addressed to `security-reviewer`; prior advisory threads m-3895/m-3896/m-3897/m-3969 remain advisory | PASS |
| **V-10 (frontend)** | No `apps/**` or `agents/**` files in the change's diff (`main`'s `apps/project-portal/src/test/helpers.tsx` test-helper change is unrelated output-capture plumbing) | N/A |

## 4. Focus-area verification (delivered code)

### 4.1 Access — authentication and authorization

- **AuthN required by default on every new/changed route:** `archetypes.py` (`list_handler`, `create_handler`, `item_handler`), `modifiers.py` (`list_handler`, `create_handler`, `item_handler`), `resolution.py` (`resolve_handler`) all wrapped with `tmf_handler(..., auth=auth_config())`; product-catalog handlers keep their delivered `auth=auth_config()`. Missing/invalid token → 401 before any work (tests pass).
- **AuthZ fail-closed Cedar:** every registry mutation calls `_authorize` (`archetypes.py:292-300`, `modifiers.py:508-516`) → `galaxy_common.policy.authorize(action="manageArchetypeRegistry", resource="ArchetypeRegistryResource")` before any load/validation; deny → 403, VP error/timeout → 503 `PolicyServiceUnavailable` (never an implicit allow). New Cedar permit is `principal is User && (roles.contains("admin") || roles.contains("serviceDesigner"))`; a Client principal has no `roles` and fails the type guard (no M2M mutation path). Product-catalog keeps `manageProductSpecification` with the delivered `has`-guarded dev-only forbid; approve/rollback actions unchanged. Reads and `archetypeResolution` are authentication-only by spec (accepted residual R-2).
- **Least-privilege IAM:** one new `ssm:GetParameter` on the exact parameter ARN (no wildcard, no `ssm:*`) on product-catalog; ServiceCatalogStack adds the `StringParameter` and no SSM runtime grant; no new DSQL/DynamoDB/Secrets/VP grant, no new secret/audience/role/queue/function. Pre-existing `dsql:DbConnectAdmin` cluster-wide grant is the delivered ICA-12 pattern (accepted). Observe: `infra/lib/project-management-stack.ts:531` holds `ssm:PutParameter`/`DeleteParameter` for its own parameter — pre-existing and outside this change's stacks; the new catalog parameter has no runtime writer.
- **No DELETE for definitions:** structural (no route in `router.py`, no SQL, contract has no DELETE); retire-never-delete; `retired → active` → 409 (`evaluate_status_change`); no reactivation path.

### 4.2 Input handling

- **Boundary validation:** closed Pydantic v2 models with `extra="forbid"` everywhere — `ArchetypeCreate`/`ArchetypeUpdate` (`archetypes.py:178-249`), `ModifierCreate` (`oneOf` enumerated/integer, `modifiers.py:174-217`), `ModifierUpdate` allow-list, `ArchetypeDeclaration`/`ModifierDeclaration` (`domain.py:629-745`), product-catalog create/update payloads (`specifications.py:283-340`). Nulls rejected (`_reject_nulls`), immutable `code`/`valueType` → 400, unknown keys → 400 naming the key, arrays and strings length-bounded, `pattern` limited to 20 variants × 20 condition pairs, `allowedValues` ≤ 50. Router bounds the request body (64 KB; 256 KB existing pattern routes).
- **Parameterized SQL only:** `registry_repository.py` and the product-catalog `repository.py` use fixed SQL literals with `%s` placeholders; filter shapes are fixed complete literals selected by presence; `fields=` and jsonb columns are evaluated in memory (never in SQL). The AST test asserts every `execute` first argument is a `Name`/`Constant` (no f-string, concatenation or format call) and the binding-spy test proves injection-shaped filters only appear in the params tuple. No `eval`/`exec`; no template, JSONata or expression evaluation of untrusted input (variant conditions are plain `modifier`/`value` pairs compared by equality in Python).
- **Path/query handling:** path ids are canonical UUIDs (non-UUID → 404); `status`/`code` filters validated; `fields=` is a top-level allow-list; resolution query id required non-empty, canonical UUID else 404, no peer call before validation.

### 4.3 Cross-catalog clients and SSRF

- **No user-influenced URL anywhere.** Product-catalog base URL is deployment config (`GALAXY_PRODUCT_CATALOG_URL`, must be `https` unless test `allow_http`). The service-catalog URL is read from the SSM parameter named by `GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER` (deployment-owned) and validated against the pinned API Gateway allowlist **before use and before caching** (`service_catalog_client.py:143-173,190-219`); a rejected/failed/missing/empty parameter is 503 before any outbound request, and a rejected URL is never cached (`_VALIDATED_ENDPOINT` set only after validation).
- **Token handling:** the caller's own `Authorization` bearer is forwarded verbatim with `X-Correlation-Id` and `traceparent`. It is held in memory only; failures are raised `from None` with a fixed message naming the peer and status class only; logs record failure type/status only. Tests assert the token never appears in logs, error bodies or exception args/causes (`test_token_never_logged_or_echoed_on_failure_paths`, `test_f_registry_forwarded_bearer_redacted_on_guarded_peer_failure`).
- **Bounded transport:** stdlib `http.client` only, 1 s connect / 3 s total, 1 MiB response cap, no redirects (status ≠ 200 → 503, Location never requested or echoed), header CR/LF/NUL refusal before any connection, URL-encoded codes/ids, closed defensive parsing of peer bodies (unknown entries ignored; malformed → 503). Guard collection read requires present/consistent `X-Total-Count`/`X-Result-Count` and `remaining == 0`, else 503 (F-2).

### 4.4 Secrets, events, audit, idempotency

- **No new secret.** Existing M2M client secret stays ARN-scoped in Secrets Manager; SSM parameter is a non-secret endpoint URL. `assert_no_secrets` runs before every audit row (`galaxy_common/audit.py:492`) and outbox row (`galaxy_common/events.py:315`); a secret-shaped definition value fails closed with a contained 500, writes no audit/outbox row, is never echoed, and does not consume the Idempotency-Key (test passes).
- **Events:** payload only `id`/`code`/`name?`/`status`; `order_id=None` (no `orderid`); outbox row written inside the same DSQL transaction as the state change; post-commit publish failures absorbed (sweeper recovers); at-least-once with consumer dedupe on `eventId`; exactly one event per create/retirement, zero on edits/rejections/resolution/seeding.
- **Audit:** append-only, read-only collection (write methods 405), entity-type vocabulary extended (`archetype`, `modifier`), actor from the verified token (`audit.current_actor()`), `created_by` server-derived (never from the payload), `environment='dev'` for environment-less definitions (R-7).
- **Idempotency:** creates require `Idempotency-Key`; delivered principal-scoped effective key (handler + authenticated principal `sub` + key hash); replay returns the original result and a failed command does not consume the key (tests pass). No DLQ/queue added by this change; registry events are at-least-once with `eventId` dedupe.

### 4.5 Frontend / AI features / dependencies

- **Frontend:** N/A — no UI, AppSync channel or browser-storage code in this change's diff.
- **Agents/MCP:** N/A — no agent, MCP tool, model profile or eval changes; obligations recorded in threat-model R-6.
- **Dependencies:** no new third-party dependency; `uvx pip-audit` no known vulnerabilities; `npm audit --omit=dev` 0 vulnerabilities; no lockfile change for a new package. The operator smoke script uses only the Python stdlib plus the already-present `boto3` (and the test-only `tests/integration/cognito_auth.py`), so it adds no package.

## 5. Threat-model mitigations verified

| Mitigation (threat-model) | Verified in code? | Where |
|---|---|---|
| AuthN on every new/changed route (401 before work) | **yes** | `archetypes.py`/`modifiers.py`/`resolution.py` `tmf_handler(auth=auth_config())`; security/integration tests |
| Fail-closed Cedar `manageArchetypeRegistry` (User-only; VP outage → 503) | **yes** | `archetypes.py:292-300`; `modifiers.py:508-516`; `service-catalog-stack.ts:209-218`; `identity-stack.ts` action/reference schema; force-fail test |
| No HTTP DELETE route / no definition DELETE SQL | **yes** | `router.py:121-134`; `registry_repository.py` (variant DELETE only); negative-route + AST tests |
| Mass assignment blocked (closed models, immutables, nulls, server-owned identity) | **yes** | `archetypes.py:139-249`; `modifiers.py:174-217`; `domain.py:629-745`; `specifications.py:283-340`; unit tests |
| SQL injection blocked (parameterized, fixed literals, in-memory jsonb/fields) | **yes** | `registry_repository.py`; `repository.py`; AST + binding-spy + `fields=`-not-in-SQL tests |
| Guard collection read fail-closed (F-2) | **yes** | `product_catalog_client.py:238-285`; fail-closed integration tests |
| Local invariant write-skew serialized (F-1) | **yes** | migration 0066; `registry_repository.py:75-93`; guard-first upserts in `archetypes.py`, `modifiers.py`, `patterns.py`; concurrency tests |
| SSM-resolved URL allowlist + least-privilege write (F-4) | **yes** | `service_catalog_client.py:143-173,190-219`; `product-catalog-stack.ts` exact-ARN `ssm:GetParameter`; no `ssm:PutParameter`; stack tests; cdk synth clean |
| Modifier domain-edit guard (F-3) | **yes** | `registry_validation.py:762-789`; `modifiers.py:766-771`; handler test |
| Bounded cross-catalog reads; no redirects; cap; header sanitisation; token never logged | **yes** | both client modules; `tests/security/test_archetype_registry_security.py` (28) |
| Fail-closed peer mapping (503 naming peer; nothing stored/audited/published) | **yes** | `archetypes.py:320-353`; `modifiers.py:534-571`; `resolution.py:77-137`; `specifications.py:422-474`; `promotions.py:1250-1293`; fail-closed suite (50) |
| `assert_no_secrets` before audit/outbox; events carry no secrets | **yes** | `galaxy_common/audit.py:492`; `galaxy_common/events.py:315`; `events.py:280-402`; secret-shaped test |
| Principal-scoped idempotency; replay safe; failed command keeps key | **yes** | delivered `galaxy_common.idempotency`; `IdempotencySpec(required=True)` on registry create handlers; unit/integration tests |
| Retire-never-delete, no reactivation (retired → active 409) | **yes** | `registry_validation.py:796-830`; `router.py`; tests |
| Pattern-retirement guard spans all archetypes (base+variant, any status) | **yes** | `registry_repository.py:619-673`; `patterns.py:352-362`; tests |
| No new secret / identity / stack / queue / always-on resource | **yes** | stack diffs; cdk synth; secret grep |
| Operator smoke script: no embedded secrets/hosts; no automated invocation; human-gated | **yes** | `scripts/smoke_archetype_registry.py` (values from `infra/cdk-outputs.dev.json` + Secrets Manager at run time); grep across tests/infra/services/packages; runbook §5; `--list-checks` exit 0 |
| `main` merge did not alter this change's source/contracts/stacks/Cedar/IAM | **yes** | `git diff --name-only 9ef50409 03f81517` — only `galaxy-python-function.ts` bundling perf under `infra/lib`, plus tests/tooling/docs outside this change |

## 6. Findings

**No blocker or major finding.** All threat-model findings F-1…F-4 are closed and
verified in code (§2). The following are advisory only and do not block PASS.

| id | Severity | Owner | File:line | Explanation | Fix guidance | Disposition |
|---|---|---|---|---|---|---|
| SEC-A1 | minor | `backend-developer` | `services/product-catalog/src/product_catalog/specifications.py:422-466` | Carried: `_registry_validate_declaration` performs the registry peer GET(s) before Pydantic shape validation of the `modifiers` payload; a malformed `modifiers` array from an authenticated, Cedar-authorized catalog manager triggers up to two bounded peer GETs and returns 503 instead of 400 if the registry is unavailable. Not an authorization bypass or injection; bounded, role-gated, rate-limited. | Optionally validate the declaration shape before the peer read. | advisory |
| SEC-A2 | nit | `backend-developer` | `services/product-catalog/src/product_catalog/service_catalog_client.py:269-285`; `services/product-catalog/src/product_catalog/promotions.py:1250-1293` | Carried: (a) `list_active_modifiers` reads `limit=1000` without paging (would fail closed, not open, above 1000 active modifiers; seed volume 8). (b) `_revalidate_restored_declaration` calls `list_active_modifiers` even when `get_archetype` returns `None` (one extra bounded GET on the fail path). | No action required at showcase volume. | advisory |
| SEC-A3 | nit | `devops-engineer` | `scripts/smoke_archetype_registry.py:373-378,910-911` | Carried: prints `_short(exc)` on sign-in/policy/SSM failures; AWS/Cognito error text does not echo the password or secret value (cognito_auth `SignInError` carries the Cognito error message only), so no credential leak; operator logs may include request ids/error detail. Throwaway Cognito users are removed best-effort in `finally`; CFS spec/pattern/retired archetype are intentionally left in dev. | Optional: print only the exception class for failure summaries. | advisory |

### Observations (non-findings)

- **Code-reviewer advisories cross-referenced (non-blocking):** RC-7 (m-3981)
  notes the operator smoke script does not apply the `https` + `*.execute-api.us-east-2.amazonaws.com`
  allowlist that `scripts/smoke-catalog-promotion.py` applies before sending
  bearer tokens. Low risk: endpoints come from the operator's locally trusted
  `infra/cdk-outputs.dev.json`; the script is operator-run, non-deployed and
  accepts no user-supplied URL. Advisory, consistent with SEC-A3. RC-8
  (`MessageAction='SUPPRESS'`), RC-9 and RC-10 (ruff formatting) are style nits.
- **Smoke-run leftovers in dev:** by design the operator smoke run leaves the
  created CFS service specification, freshly published pattern and retired
  archetype in dev (the draft product specification and throwaway Cognito users
  are cleaned up). Because the pattern is referenced by the retired archetype
  it cannot be retired (R-9); each run creates uniquely suffixed objects.
  Dev-only demo data, not a security issue.
- **Merge observation:** `main`'s `perf` commit adds a persistent local
  requirements-export cache for CDK Lambda bundling under
  `GALAXY_BUNDLE_CACHE_DIR` or `os.tmpdir()` and excludes cache dirs from
  assets. This is build-machine tooling; it stores only `uv export`
  requirements (names/versions, no secrets), uses a temp-file + rename write,
  and changes no IAM role, env var or deployed resource. `.factory/config.json`
  `autoApprove: true` reflects AGENTS.md §8.8 (director Git writes
  pre-approved once gates pass) — factory tooling, not an application access
  control; specialists still never run Git writes.
- **Pre-existing `ssm:PutParameter`:** `infra/lib/project-management-stack.ts:531`
  holds `ssm:PutParameter`/`DeleteParameter` for its own parameter — pre-existing,
  outside this change's stacks; the new
  `/galaxy/<env>/service-catalog/api-endpoint` parameter has no runtime writer
  (verified by grep, stack tests, synth and the runbook).
- **Cross-database write skew (R-1)** and **auth-only reads (R-2)** remain the
  accepted residuals; no new evidence changes their disposition.

## 7. Residual risks (accepted — threat-model §7 R-1…R-10)

R-1 cross-database guard-vs-activation write skew (accepted, ADR-0035); R-2
auth-only reads (accepted by spec); R-3 VS-ADV-1 legacy declaration-less active
rows + approval copies declaration verbatim (accepted; legacy behavior pinned by
tests); R-4 VS-ADV-2 active archetype may reuse a pattern held by a retired
archetype (accepted); R-5 M2M resolution callers outside the product-catalog
audience fail closed 503 (accepted, no audience change); R-6 future agent/MCP
obligations (out of scope); R-7 audit `environment='dev'` for environment-less
definitions (accepted, documented); R-8 retired definitions remain
content-editable (accepted precedent, audited); R-9 patterns referenced by any
archetype cannot be retired (accepted by spec); R-10 single guard-row hot-row
serialization with bounded OCC retries → 503 (accepted trade-off). No new
residual was introduced by the implementation, the task-10.x files or the `main`
merge.

## 8. Board record

- Open threads addressed to `security-reviewer` for this run: **none**
  (`board threads --open --to security-reviewer --change add-archetype-registry
  --run 37c9e28f-645a-4d26-97f4-93bd1028e259` → no threads).
- Prior-review advisories remain non-blocking: SEC-A1 / SEC-A2 on m-3895
  (corrected body in reply m-3897) and m-3896, owner `backend-developer`;
  SEC-A3 on m-3969, owner `devops-engineer`.
- Threat-model cycle-1 threads m-3136 (F-1, major), m-3138 (F-2), m-3137 (F-3)
  and m-3135 (F-4) are present on the board and closed/resolved by the raiser.

## 9. Checks run in this review (on merged digest `239ed07e…`)

- `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-archetype-registry` before and after review → `239ed07ec64f545f6d3736d3e5e801d9467929389ee3cda84ad72cfd6fc5cc4d` (matches assigned).
- `uv run pytest services/service-catalog -q` → 1228 passed; `services/product-catalog -q` → 572 passed; `packages/py-common -q` → 439 passed.
- `uv run pytest tests/security/test_archetype_registry_security.py tests/security/test_service_catalog_security.py -q` → 51 passed.
- `uv run pytest tests/integration/test_archetype_registry_local.py tests/integration/test_archetype_registry_fail_closed_local.py -q` → 71 passed.
- `uv run pytest services/service-catalog/tests/test_registry_concurrency.py .../test_archetypes.py .../test_modifiers.py .../test_registry_repository.py -q` → 265 passed.
- `uv run pytest services/service-catalog/tests/test_seed.py .../test_service_catalog_migrations.py .../test_service_catalog_events.py .../test_api_router.py .../test_patterns.py .../test_guards.py -q` → 293 passed.
- `uv run pytest services/product-catalog/tests/test_service_catalog_client.py .../test_product_catalog_domain.py -q` → 238 passed.
- `uv run pytest services/product-catalog/tests/test_product_catalog_migrations.py .../test_product_catalog_seed.py .../test_specifications.py .../test_promotions.py -q` → 173 passed.
- `npm run test -w @galaxy/infra` → 32 suites / 653 tests passed.
- `uv run pytest -q` in `infra/lambda/service-catalog-migrations` (16 passed) and `infra/lambda/product-catalog-migrations` (16 passed).
- `AWS_PROFILE=aws-toolkit npx cdk synth Galaxy-dev-ServiceCatalog Galaxy-dev-ProductCatalog Galaxy-dev-Identity -c env=dev` → exit 0, cdk-nag `AwsSolutionsChecks` active, no nag errors.
- `uvx pip-audit` → no known vulnerabilities; `npm audit --omit=dev` → 0 vulnerabilities.
- Secret grep over changed source trees and the two new files → no credential values (only pre-existing ARN/secret-name references, comments and the smoke script's Secrets Manager name reference).
- `python3 -m py_compile scripts/smoke_archetype_registry.py` → OK; `python3 scripts/smoke_archetype_registry.py --list-checks` → exit 0, 12 checks (C01–C12).
- `git grep -n smoke_archetype_registry -- tests services packages infra scripts package.json` → no automated invocation (only the script's own docstring).
- `git diff --name-only 9ef50409 03f81517` → 98 files; none in `services/service-catalog/src`, `services/product-catalog/src`, `packages/py-common/src`, `contracts/`, or the change's stacks; only `infra/lib/constructs/galaxy-python-function.ts` under `infra/lib` (bundling perf, no IAM/env/secret change).
- `git diff --stat 03f81517` → working-tree delta vs merged base is only agent prompt files, `factory/log.md` and `factory/test-report.md`; smoke script and runbook sha256 unchanged vs `9ef50409`.
- `npx openspec validate add-archetype-registry --strict` → valid.
- `node .factory/node_modules/software-factory/bin/software-factory.mjs board threads --open --to security-reviewer --change add-archetype-registry --run 37c9e28f-645a-4d26-97f4-93bd1028e259` → no open threads.

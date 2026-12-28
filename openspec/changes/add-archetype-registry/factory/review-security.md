# Security review: add-archetype-registry (code stage)

- **Stage:** review-security · **Reviewer:** security-reviewer · **Date:** 2026-12-28
- **Mode:** code — reviewed the delivered implementation in this checkout
  (`change/add-archetype-registry`, base `a56c4409`, working tree) against
  `openspec/changes/add-archetype-registry/factory/threat-model.md` (PASS, re-run
  cycle 1 — F-1…F-4 closed, residuals R-1…R-10 accepted), `design.md`
  (Security and IAM, Configuration, Error model, Integration, Concurrency),
  `specs/{product-catalog,service-catalog,fulfillment-patterns}/spec.md`,
  `contracts/openapi/{product-catalog,service-catalog}.yaml`,
  `contracts/asyncapi/service-catalog.yaml`, ADR-0034/0035, and AGENTS.md
  §7/§8.4/§8.6.
- **Implementation digest (verified before and after review, equals assigned):**
  `aee2fc8c90a0efc4e624d9e7e4a7528c5fb1d96c03ecbc36a782c2b1ded9d0fa`
- **Test receipt (`testRun`):** `c40495a4-8915-4629-9928-0345c7303941:1`
  (validation receipt `d77ae105-c8c5-4f1f-adc3-ec3e51de9de1:1`)
- **Prior security review:** the same change passed at digest `e20aabd9…`
  (review-security, 2026-12-27). This review re-verifies the whole change on
  the new digest after tasks 10.1 and 10.2 landed.
- **Verdict: PASS** — no blocker, no major, no open security finding. Three minor
  advisory items (all non-exploitable; owner `backend-developer` /
  `devops-engineer`, advisory only) and several observations are recorded below.
  Every required mitigation of the threat model is verified **in the delivered
  code**, not only in tests. The four earlier threat-model findings (F-1 major,
  F-2/F-3/F-4 minor) are closed and their fixes are present in the code;
  residuals R-1…R-10 remain accepted.

## 0. Delta since the prior security review (tasks 10.1 and 10.2)

The only implementation delta on this digest is **two new, non-deployed
files** — no source, contract, spec, stack, test or lockfile changed:

| File | Task | Nature |
|---|---|---|
| `docs/runbooks/archetype-registry-release.md` (393 lines) | 10.1 | Documentation-only human-gated release runbook (no executable code) |
| `scripts/smoke_archetype_registry.py` (949 lines) | 10.2 | Operator-run post-deploy smoke script (not deployed, not imported by tests) |

Confirmed: `git diff --stat a56c4409` still lists the same 68 tracked files as
the prior review; the two files above are the only new untracked files beyond
the prior set (`docs/runbooks/archetype-registry-operations.md` was already
present). Suite results on this digest are identical to the prior review.

### 0.1 `scripts/smoke_archetype_registry.py` — verified

- **No embedded secrets or host literals.** Static scan (grep for `AKIA`,
  `arn:aws`, `https?://`, `BEGIN … PRIVATE KEY`, `api_key=`, `token=`,
  `password=` values) is clean. The only secret-adjacent constant is the
  **secret name** `galaxy/dev/identity/admin-user-password` (a Secrets Manager
  reference, not a value), read at run time via `get_secret_value`
  (`secret_value`, lines 270-275). Endpoints, Cognito client/pool ids and the
  policy-store id are read from `infra/cdk-outputs.dev.json` (lines 349-364);
  the only host-like literals are the AWS region constant `us-east-2` and the
  Cognito email attribute domain `galaxy-dev.example` (not a request target).
  The runbook carries `<account>` placeholders only; its one `arn:aws:ssm:…`
  string is the documented exact-ARN grant with `<account>` unexpanded (no real
  account/credential).
- **Secrets handling.** The admin password comes from Secrets Manager and is
  passed only into `cognito_auth.sign_in`; it is never printed. Throwaway
  `serviceDesigner` / `catalogManager` Cognito users are created with
  `secrets.choice`-generated 20-character passwords (`_strong_password`, lines
  286-297, CSPRNG) and deleted best-effort in the `finally` block (lines
  924-938). Access tokens are held in local variables and never printed;
  `http()` prints only API responses (`_short(text)`), which are catalog
  definitions/TMF errors — no tokens or secret values. `cognito_auth.sign_in`
  surfaces Cognito `InitiateAuth` errors without echoing the password.
- **TLS / transport.** `urllib.request.urlopen` with default certificate
  verification; fixed 60 s timeout; no custom SSL context or redirect-to-host
  behaviour controlled by input. The script is an operator tool, not a deployed
  component: it takes no user-supplied URL and reads endpoints from the
  operator's own outputs file — no SSRF surface.
- **Not invoked by any automated test.** Grep over `tests/`, `services/`,
  `packages/`, `infra/test`, `infra/lib`, `infra/package.json`, `package.json`
  finds no reference to `smoke_archetype_registry`; the script has no
  `test_` name and only runs under `if __name__ == "__main__"`. Mentions exist
  only in the runbook, `tasks.md`, board messages and the test report.
- **Offline checks pass.** `python3 -m py_compile
  scripts/smoke_archetype_registry.py` → OK; `python3
  scripts/smoke_archetype_registry.py --list-checks` → exit 0, 12 checks C01–C12
  covering the design deploy smoke sequence (seeded archetypes/modifiers,
  declaration create, freshly published pattern, archetype create 201+Location,
  resolution PONR name+stepId, retire 200, catalogManager 403 / serviceDesigner
  201, DELETE 404, unauthenticated 401, `manageArchetypeRegistry` policy,
  SSM parameter resolve). No AWS or deploy call was made in this review.
- **Operator-only, human-gated.** The runbook states plainly that automated
  deployment is disabled (`stages.deploy = false`, AGENTS.md §4.4), that no
  agent runs `cdk deploy`/`cdk destroy`/mutating AWS commands, that every
  deploy command is an approval point, and that the human decides cleanup. The
  script's cleanup deletes only the draft product specification it created
  (product-catalog guarded DELETE on a non-active, unreferenced row) and the
  two throwaway users.

### 0.2 `docs/runbooks/archetype-registry-release.md` — verified

- Human-gated release procedure only; documents unchanged deploy order
  `ProductCatalog → ServiceCatalog` ending in `dev`, the local verification
  gate (typecheck/lint/build/test/synth — synth clean, zero new
  acknowledgments), the synth assertions (one exact-ARN `ssm:GetParameter`, no
  runtime `ssm:PutParameter`, one SSM `String` parameter in
  `Galaxy-dev-ServiceCatalog`, exact Cedar policy, Identity schema entry, no
  new stack/Lambda/HTTP API/SQS/secret/DynamoDB), the authorization matrix,
  V-5/V-6 rows, additive rollback notes, and the human cleanup decision
  (AGENTS.md §4.4).
- No secrets, real account ids or live endpoints embedded (`<account>`
  placeholder; parameter names and ARNs are non-secret references).
- Correctly records the pre-existing `Galaxy-dev-ProjectManagement`
  `DocumentPolicySeedFunction` `ssm:PutParameter` as the only app-wide
  `ssm:PutParameter`, unchanged and outside this change; the catalog stacks
  granted on this change hold none.
- No destructive or mutating command is executed by any agent; teardown is
  documented as approval-gated (referencing `docs/runbooks/deploy-dev.md`) and
  warns that the registry DDL survives stack destroy (dev-only) and that
  tables/rows are a manual human-only action.

## 1. Verdict rationale

The security weight of this change is integrity of the catalog governance
vocabulary (archetype/modifier definitions, product-specification declarations,
pattern reservation/retirement guards), the new reverse cross-catalog edge
(`product-catalog` → `service-catalog` via an SSM-resolved URL forwarding the
caller's own token), and fail-closed authorization/availability. No customer,
order, payment, PII, agent or UI surface exists. The new task-10.x files add no
attack surface: a documentation runbook and an operator-invoked, non-deployed
smoke script with no embedded secrets/hosts and no automated invocation.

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

Checked fresh in this checkout on digest `aee2fc8c…`: security suite 51 passed;
local integration suites 71 passed; service-catalog registry/concurrency/
archetype/modifier/repository suite 265 passed; service-catalog seed/migration/
events/router/patterns/guards suite 293 passed; product-catalog client+domain
suite 238 passed; product-catalog migration/seed/specifications/promotions
suite 173 passed; infra full suite 32 suites / 653 tests passed;
`npx cdk synth` exit 0 with cdk-nag `AwsSolutionsChecks` active (no nag errors);
`uvx pip-audit` → no known vulnerabilities; `npm audit --omit=dev` → 0
vulnerabilities; secret grep over changed source trees and the new files →
clean; smoke script `py_compile` OK and `--list-checks` exit 0 (12 checks);
`npx openspec validate add-archetype-registry --strict` valid; open board
threads addressed to `security-reviewer` for this run: none.

## 2. Threat-model finding fixes verified in code (F-1…F-4)

| Finding | Fix claimed | Verified in delivered code? | Where |
|---|---|---|---|
| **F-1 (major, closed)** — local cross-row invariants not serialized; DSQL snapshot write-skew | `service_catalog_registry_guard` row (migration 0066), const key `archetype-registry`, upserted first inside every archetype/modifier write transaction and the `published → retired` pattern transaction; validation re-run inside the OCC-retried body | **yes** | Migration `0066_service_catalog_registry_guard.sql`; `registry_repository.py:75-93` (`_UPSERT_REGISTRY_GUARD` fixed literal, key bound); `archetypes.py:606-608` (create) and `:736-738` (patch) upsert first, then reload + `validate_archetype_candidate` inside `work`; `modifiers.py:672` (create) and `:749` (`_patch_work`) upsert first + local guards re-evaluated inside; `patterns.py:303-306` upserts on `target == "retired"` before the guard checks; concurrency tests (`test_registry_concurrency.py`, 13 tests incl. mutation check `test_v1_d_mutation_check_suppressing_guard_upsert_breaks_the_invariant` and `test_v1_f_occ_conflict_on_every_attempt_is_503_with_no_outbox_row`) pass |
| **F-2 (minor advisory, closed)** — guard collection read truncation not fail-closed | `list_active_product_specs` requires present/consistent `X-Total-Count`/`X-Result-Count`, returns only when `remaining == 0`, else 503 naming product-catalog | **yes** | `product_catalog_client.py:238-285` (page cap `_MAX_PAGES=10`, `remaining == 0` return, `inconsistent collection paging` / `collection not exhausted` → `_unavailable` → 503); `archetypes.py:328-353` / `modifiers.py:542-571` propagate as 503 and write nothing; `test_archetype_registry_fail_closed_local.py` page-cap/deadline/inconsistent-header tests pass |
| **F-3 (minor advisory, closed)** — modifier domain edit leaves active archetype variant condition referencing a disallowed value | On enumerated `allowedValues` edit, evaluate every active archetype's variant conditions against the candidate; any removed value in use → 409 naming the archetype | **yes** | `registry_repository.py:641-645,731-756` (`active_archetype_conditions_for_modifier`, jsonb decoded in memory, never in SQL); `registry_validation.py:762-789` (`validate_modifier_allowed_values_edit`); `modifiers.py:766-771` runs it inside `_patch_work`; `test_f3_modifier_domain_edit_guard_rejects_removal_naming_archetype` and the integration F-3 test pass (409 naming archetype, state unchanged, no audit/outbox/event) |
| **F-4 (minor advisory, closed)** — SSM-resolved URL is the destination for the forwarded caller token; pin host allowlist and parameter write least privilege | URL validated against the deployment-fixed allowlist before use/cache (rejected URL never cached); only CloudFormation writes the parameter; no runtime role holds `ssm:PutParameter` | **yes** | `product_catalog/service_catalog_client.py:143-173` (`https` only; rejects whitespace/control/`?#@\`; no userinfo; port absent or 443; host `_ALLOWED_HOST = [a-z0-9]+\.execute-api\.us-east-2\.amazonaws\.com` fullmatch; path exact `BASE_PATH`), `_resolve_endpoint:190-219` validates before caching (`_VALIDATED_ENDPOINT`) and raises 503 before any outbound call; `infra/lib/product-catalog-stack.ts` adds one `ssm:GetParameter` on the exact parameter ARN, no wildcard, no `ssm:*`; `infra/lib/service-catalog-stack.ts:453-459` creates the `StringParameter` (no SSM grant on any runtime role); `infra/test/{product,service}-catalog-stack.test.ts` assert no stack role policy contains `ssm:PutParameter` (653/653 full infra suite pass); out-of-allowlist/SSM-failure tests pass |

## 3. Build verification checklist V-1…V-8 (checked against code and fresh runs)

| Item | Evidence verified | Result |
|---|---|---|
| **V-1 (F-1 guard serialization)** | Guard upsert is the first statement of every archetype/modifier write transaction and the pattern-retirement transaction (`archetypes.py:606,736`; `modifiers.py:672,749`; `patterns.py:303-306`); validation runs after the upsert inside `db.transaction(work, ...)`; `test_registry_concurrency.py` 13 tests pass (two creates → one 201/one 400; pattern retire vs create; modifier retirement/domain edit vs archetype create/edit; mutation check; invariant reads; OCC exhaustion → 503 no outbox) | PASS |
| **V-2 (negative routes, no definition DELETE)** | `router.py:121-134` registers `/archetype[/{id}]` and `/modifier[/{id}]` GET/POST/PATCH only, `archetypeResolution` GET only; any other method/shape → `_match` None → TMF 404; no DELETE SQL for definition rows (`registry_repository.py` only `DELETE FROM service_catalog_archetype_variant` same-transaction replace; AST test `test_registry_repository_sql_is_parameterized_and_has_no_fstring_sql`); security + integration negative-route tests pass | PASS |
| **V-3 (fail-closed matrix)** | `tests/integration/test_archetype_registry_fail_closed_local.py` (50 tests) passes: guard routes × timeout/transport/5xx/401/403/302/malformed/oversize/inconsistent headers/empty page/page cap/deadline; resolution failures; product-catalog declaration create against SSM failure, missing/empty, 8 out-of-allowlist URLs, redirect, header injection, malformed/oversize, second-call failures; patch/transition/rollback failures; OCC exhausted; legacy rows — each asserting 503 naming the peer, state unchanged, no audit, no outbox, no event | PASS |
| **V-4 (backfill parity, seed declarations, legacy guard)** | `test_product_catalog_migrations.py`/`test_product_catalog_seed.py` pass (173 with specs+promotions): 0030–0033 in order, idempotent backfill of exactly the seed rows, parity with `seed_ids()`/`seed_declarations`, async index on `archetype_code` only; legacy rows read without a declaration and guards ignore a declaration-less active row (`validate_active_declarations`: `if not archetype_code and not declarations: continue`); `if archetype is not None` in `spec_to_resource` | PASS |
| **V-5 (Cedar rows)** | `infra/lib/service-catalog-stack.ts:209-218` exact `manageArchetypeRegistry` permit (User-only, admin or serviceDesigner); `infra/lib/identity-stack.ts` adds the action/reference resource type (`AppliesTo principalTypes: ['User']`, no permit); infra tests assert the exact statements, no forbid on this action, catalogManager absent from the action (653/653 pass). Python: fail-closed deny 403; `GALAXY_POLICY_FORCE_FAIL=true` → 503 on every mutation with reads 200 (`test_f_registry_policy_force_fail_503_on_every_mutation_and_reads_up` passes); missing token → 401; the runbook records the deploy-smoke role matrix and the operator smoke C08/C11 rows | PASS (local); live deploy smoke row remains human-gated |
| **V-6 (devops infra)** | `npx cdk synth Galaxy-dev-ServiceCatalog Galaxy-dev-ProductCatalog Galaxy-dev-Identity -c env=dev` **exit 0** with cdk-nag `AwsSolutionsChecks` registered (no nag errors); full infra suite 32 suites / 653 tests pass; one new exact-ARN `ssm:GetParameter` on product-catalog; no `ssm:PutParameter` in either catalog stack (grep + stack tests; the only app-wide `ssm:PutParameter` is the pre-existing `ProjectManagement` `DocumentPolicySeedFunction`, unchanged, outside this change); SSM parameter created by ServiceCatalogStack; no new secret/audience/stack/function/queue. Task 10.1 runbook reviewed: human-gated deploy sequence ending in `dev`, local gate, synth assertions, authorization matrix, V-5/V-6 rows, rollback notes, cleanup decision. Task 10.2 smoke script verified offline (`py_compile` OK, `--list-checks` C01–C12 exit 0, no embedded endpoints/secrets, not invoked by any automated test). No deployment or AWS mutation run (human gate) | PASS (synth/local/offline) |
| **V-7 (outbox/event assertions)** | `events.py:280-402`: `ArchetypeStateChangeEvent`/`ModifierStateChangeEvent` payload only `id`/`code`/`name?`/`status`, `order_id=None`, outbox written via `OutboxWriter.write` (`assert_no_secrets` at `events.py:315`); write only on create/retirement; content edits/rejections/resolutions/negative routes publish nothing (`test_service_catalog_events.py`, contract event tests, `test_f_registry_secret_shaped_value_fails_closed_before_audit_or_outbox`); correlation forwarded to peer reads | PASS |
| **V-8 (cross-client security)** | `tests/security/test_archetype_registry_security.py` (28) + `tests/security/test_service_catalog_security.py` (4 new) pass: 1 s/3 s/1 MiB constants and connect-timeout propagation; 302 not followed (one connection, Location never requested/echoed, `__cause__`/`__context__` None); oversize fails closed before parse; CR/LF/NUL header refusal before any outbound call (both clients); token absent from logs/errors/exception args; error mapping to 503 `UpstreamUnavailable` naming the peer with status class only, no upstream body/headers; archetype code pattern validated before endpoint resolution/URL construction and URL-encoded; `fields=` absent from the repository module; AST + binding-spy proof that SQL is fixed literals with `%s` params and no definition DELETE; F-3 guard through the real handler | PASS |
| **V-9 (review-security inputs)** | `uvx pip-audit` → *No known vulnerabilities found*; `npm audit --omit=dev` → *found 0 vulnerabilities*; secret grep over `services/*/src`, `infra/lib`, `packages/py-common/src` and the two new files → only pre-existing ARN/secret-name references and comments, no credential values; no new third-party dependency (stdlib `http.client`); no open thread addressed to `security-reviewer`; prior advisory threads m-3895/m-3896/m-3897 remain advisory | PASS |
| **V-10 (frontend)** | No `apps/**` or `agents/**` files in the diff | N/A |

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

- **Frontend:** N/A — no UI, AppSync channel or browser-storage code in the diff.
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

## 6. Findings

**No blocker or major finding.** All threat-model findings F-1…F-4 are closed and
verified in code (§2). The following are advisory only and do not block PASS.

| id | Severity | Owner | File:line | Explanation | Fix guidance | Disposition |
|---|---|---|---|---|---|---|
| SEC-A1 | minor | `backend-developer` | `services/product-catalog/src/product_catalog/specifications.py:422-466` | Carried from the prior review: `_registry_validate_declaration` performs the registry peer GET(s) before Pydantic shape validation of the `modifiers` payload (`domain.validate_declaration` runs `ArchetypeDeclaration` after the client calls). An authenticated, Cedar-authorized catalog manager sending a malformed `modifiers` array triggers up to two bounded peer GETs and, if the registry is unavailable, gets a 503 instead of a 400. Not an authorization bypass or injection; bounded, role-gated, rate-limited. | Optionally validate the declaration shape before the peer read so malformed payloads answer 400 with no outbound call and no peer dependency. | advisory |
| SEC-A2 | nit | `backend-developer` | `services/product-catalog/src/product_catalog/service_catalog_client.py:269-285`; `services/product-catalog/src/product_catalog/promotions.py:1250-1293` | Carried from the prior review: (a) `ServiceCatalogClient.list_active_modifiers` reads `limit=1000` without paging — if the active-modifier collection ever exceeded 1000 rows the client would see a subset and declaration validation would fail closed (400 naming an unknown modifier), not fail open (seed volume is 8). (b) `_revalidate_restored_declaration` calls `list_active_modifiers` even when `get_archetype` returns `None` (rule 1 would already refuse), adding one bounded GET on the fail path. | No action required at showcase volume; optionally page the modifier list and skip the second GET when the archetype view is `None`. | advisory |
| SEC-A3 | nit | `devops-engineer` | `scripts/smoke_archetype_registry.py:373-378,910-911` | The operator smoke script prints `_short(exc)` on sign-in/policy/SSM failures. AWS/Cognito error text does not echo the password or secret value (verified in `tests/integration/cognito_auth.py`: `SignInError` carries the Cognito error message only), so no credential leaks; the output may still include request ids/error detail in operator logs. Also the throwaway Cognito users are removed best-effort in `finally` (lines 924-938) and the freshly created CFS spec/pattern/retired archetype are intentionally left in dev. | Optional: print only the exception class for failure summaries; no change required for release. | advisory |

### Observations (non-findings)

- **Smoke-run leftovers in dev:** by design the operator smoke run (task 10.2) leaves the created CFS service specification, the freshly published pattern and the retired archetype in dev (the draft product specification and throwaway Cognito users are cleaned up). Because the pattern is referenced by the retired archetype it cannot be retired (R-9); each run creates uniquely suffixed objects. Dev-only demo data, not a security issue; noted for the operator.
- **Pre-existing `ssm:PutParameter`:** `infra/lib/project-management-stack.ts:531` holds `ssm:PutParameter`/`DeleteParameter` for its own parameter. This is pre-existing and outside this change's stacks; the new `/galaxy/<env>/service-catalog/api-endpoint` parameter has no runtime writer (verified by grep, stack tests and synth; the runbook records this accurately).
- **Cross-database write skew (R-1):** the guard-vs-activation race across the two DSQL clusters remains the accepted residual (both handlers re-read the peer immediately before the OCC-retried write and re-validate; resolution reports stale declarations as 409). No new evidence changes this disposition.
- **Auth-only reads (R-2):** any valid token reads archetype/modifier definitions and resolution output; catalog definitions contain no PII or customer data. Accepted by spec and consistent with the delivered catalog read model.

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
residual was introduced by the implementation or the task-10.x files.

## 8. Board record

- Open threads addressed to `security-reviewer` for this run: **none**
  (`board threads --open --to security-reviewer --change add-archetype-registry
  --run ade21268-5d42-4362-a1a4-f055e8bb11da` → no threads).
- Prior-review advisories remain non-blocking: SEC-A1 / SEC-A2 on m-3895
  (corrected body in reply m-3897) and m-3896, owner `backend-developer`.
- SEC-A3 is a nit advisory: posted as a non-actionable board message m-3969
  with owner `devops-engineer`; it allows PASS.
- Threat-model cycle-1 threads m-3136 (F-1, major), m-3138 (F-2), m-3137 (F-3)
  and m-3135 (F-4) are present on the board and closed/resolved by the raiser.

## 9. Checks run in this review (on digest `aee2fc8c…`)

- `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-archetype-registry` before and after review → `aee2fc8c90a0efc4e624d9e7e4a7528c5fb1d96c03ecbc36a782c2b1ded9d0fa` (matches assigned).
- `uv run pytest tests/security/test_archetype_registry_security.py tests/security/test_service_catalog_security.py -q` → 51 passed.
- `uv run pytest tests/integration/test_archetype_registry_local.py tests/integration/test_archetype_registry_fail_closed_local.py -q` → 71 passed.
- `uv run pytest services/service-catalog/tests/test_registry_concurrency.py .../test_archetypes.py .../test_modifiers.py .../test_registry_repository.py -q` → 265 passed.
- `uv run pytest services/service-catalog/tests/test_seed.py .../test_service_catalog_migrations.py .../test_service_catalog_events.py .../test_api_router.py .../test_patterns.py .../test_guards.py -q` → 293 passed.
- `uv run pytest services/product-catalog/tests/test_service_catalog_client.py .../test_product_catalog_domain.py -q` → 238 passed.
- `uv run pytest services/product-catalog/tests/test_product_catalog_migrations.py .../test_product_catalog_seed.py .../test_specifications.py .../test_promotions.py -q` → 173 passed.
- `npm run test -w @galaxy/infra` → 32 suites / 653 tests passed.
- `AWS_PROFILE=aws-toolkit npx cdk synth Galaxy-dev-ServiceCatalog Galaxy-dev-ProductCatalog Galaxy-dev-Identity -c env=dev` → exit 0, cdk-nag `AwsSolutionsChecks` active, no nag errors.
- `uvx pip-audit` → no known vulnerabilities; `npm audit --omit=dev` → 0 vulnerabilities.
- Secret grep over changed source trees and the two new files → no credential values (only pre-existing ARN/secret-name references, comments and the smoke script's Secret Manager name reference).
- `python3 -m py_compile scripts/smoke_archetype_registry.py` → OK; `python3 scripts/smoke_archetype_registry.py --list-checks` → exit 0, 12 checks (C01–C12).
- Grep for `smoke_archetype_registry` across `tests/`, `services/`, `packages/`, `infra/` → no automated invocation.
- `git diff --stat a56c4409` → 68 tracked files unchanged from the prior review; the two new untracked files are the task-10.x delta.
- `npx openspec validate add-archetype-registry --strict` → valid.
- `node .factory/node_modules/software-factory/bin/software-factory.mjs board threads --open --to security-reviewer --change add-archetype-registry --run ade21268-5d42-4362-a1a4-f055e8bb11da` → no open threads.

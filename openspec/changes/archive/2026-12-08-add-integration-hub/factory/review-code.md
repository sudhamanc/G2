# Code review: add-integration-hub (review-code stage)

- **Stage:** review-code (mode `code`, after tests pass) · **Author:** code-reviewer · **Date:** 2026-12-07
- **Verdict:** **CHANGES_REQUESTED** — one **blocker** (CR-01) and two **major** findings (CR-02, CR-03).
  Per the verdict rules, any blocker or major → `CHANGES_REQUESTED`. All three are deployment-wiring /
  correctness defects that the local suites structurally cannot catch (they fake `authenticate` and set the
  stub env directly), so they are the m-0015 lesson ("local green, deployed path broken") recurring.
- **Inputs reviewed:** the files-changed list in the handoff (all of `services/integration-hub/src/integration_hub/`,
  `services/integration-hub/migrations/`, `services/integration-hub-stub/`, `packages/py-common/src/galaxy_common/secrets.py`,
  `infra/lib/{integration-hub-stack,integration-hub-stub-stack,identity-stack}.ts`, `infra/lib/constructs/galaxy-http-api.ts`,
  `infra/bin/galaxy.ts`, `tests/{contract,security,integration}/`), `openspec/changes/add-integration-hub/{proposal,design,tasks}.md`,
  `specs/integration-hub/spec.md`, `factory/{test-report,threat-model,review-security}.md`, `contracts/openapi/integration-hub.yaml`,
  the delivered consumer-side seam `services/inventory-sync/src/inventory_sync/hub_adapter.py` (on branch
  `change/add-inventory-sync`), AGENTS.md §8, and the `galaxy-integration-hub` / `galaxy-dsql` / `galaxy-durable-functions` skills.
  git HEAD `4c322c8` (branch `change/add-integration-hub`).
- **Method:** read every changed module; re-ran the local suites (below); probed the SSRF parser, the audience
  config and the stub env wiring on this machine; cross-checked the stack env against the code env for every
  Lambda; verified the GALAXY_HUB_SEAM wire shapes against the delivered `hub_adapter.py`; read the board threads
  m-0352/m-0356 (review-requests) and answered m-0352 in-thread (m-0371).

---

## 0. Local suites re-run (exit criteria: confirm green)

All green on this machine at `4c322c8`:

| Suite | Command | Result |
|---|---|---|
| Service units (hub + stub) + py-common | `uv run pytest services/integration-hub/tests services/integration-hub-stub/tests packages/py-common/tests -q` | **439 passed** |
| Contract + security + integration (local) | `uv run --with schemathesis pytest tests/contract/test_integration_hub_contract.py tests/security/test_integration_hub_security.py tests/integration/test_integration_hub_local.py -q` | **126 passed** |
| Lint / types | `uv run ruff check src/` + `uv run mypy --strict src/integration_hub` (integration-hub) | **clean** (18 files, no issues) |

This matches `factory/test-report.md` (regression re-test PASS). The suites are sound; the defects below are
**outside** what they exercise (deployed env wiring, cross-call idempotency collisions).

---

## 1. Findings

Severity key: **blocker** / **major** (→ CHANGES_REQUESTED) · **minor** / **nit** (follow-up). Each finding is
posted to the board addressed to its owner (refs in parentheses).

### CR-01 — BLOCKER — router JWT audience reads the wrong env var; deployed management API 401s every user token

- **File:** `services/integration-hub/src/integration_hub/config.py:81-95` (`auth_config()`); stack side
  `infra/lib/integration-hub-stack.ts:206-212`. Board: **m-0365**. Owner: **backend-developer**.
- **Problem:** `auth_config()` builds the router's `AuthConfig.audience` from `GALAXY_HUB_AUDIENCE_CLIENT_IDS`
  **only**. The stack sets the audience the delivered way — `GALAXY_AUTH_AUDIENCE` = PKCE web client + caller M2M
  client ids — and the code never reads `GALAXY_AUTH_AUDIENCE`. The delivered pattern (product-ordering
  `config.py:39`, event-hub `config.py:35`, identity stack) is to read `GALAXY_AUTH_AUDIENCE`.
- **Why it matters:** a Cognito user-pool access token's `aud` is the PKCE web client id (`_audience_candidates`
  returns `aud` when present). That id is **not** in the audience the code uses (caller M2M ids only), so
  `galaxy_common.auth.authenticate` raises `InvalidAudience` → **401 on every management route** — the entire
  management API (registry CRUD, mappings, onboarding, test call) is dead after deploy. And until the D16
  `hub_caller` seed lands, `GALAXY_HUB_AUDIENCE_CLIENT_IDS` is empty → the audience is empty → **every** token
  401s, seam included. Verified on this machine with the stack's exact env:
  `auth_config().audience == ('callerclient456',)` — `webclient123` absent.
- **Why the suites missed it:** the contract/security harnesses fake `authenticate` (shape gate only), so the
  audience wiring is never exercised against the real `AuthConfig`.
- **Suggested fix:** in `config.auth_config()`, read `GALAXY_AUTH_AUDIENCE` for the audience (the delivered
  pattern), optionally merging `GALAXY_HUB_AUDIENCE_CLIENT_IDS` as additional entries. Add a unit test pinning
  the audience from `GALAXY_AUTH_AUDIENCE` (real env, no fake). No stack change needed if the code follows the
  convention; otherwise align the env names.

### CR-02 — MAJOR — stub handler reads `STUB_*` env names but the deployed stack sets `GALAXY_*`; deployed stub never delivers callbacks

- **File:** `services/integration-hub-stub/src/integration_hub_stub/handler.py:82,88,261`; stack side
  `infra/lib/integration-hub-stub-stack.ts:93-98`. Board: **m-0366**. Owner: **backend-developer** (coordinate
  devops-engineer + test-engineer).
- **Problem:** the stub stack sets `GALAXY_HUB_CALLBACK_URL`, `GALAXY_STUB_CALLBACK_SECRET_ARN`,
  `GALAXY_STUB_SEED`; the stub handler reads `STUB_CALLBACK_SECRET_ARN`, `STUB_CALLBACK_SECRET`,
  `STUB_HUB_CALLBACK_URL`. The names disagree on every side: the jest stack test asserts the `GALAXY_*` names,
  the local suites monkeypatch the `STUB_*` names — so **both** test families pass while the deployed stub is broken.
- **Why it matters:** `STUB_HUB_CALLBACK_URL` is empty → `if url:` is false → the stub **never posts its signed
  callback**; the secret env is empty → it would sign with an empty secret anyway. The async callback leg — task
  8.4's "a real signed callback from the deployed stub completing a real correlation row" and the demo's headline
  callback flow — cannot run against the deployed stub. This is the m-0015 lesson exactly.
- **Suggested fix:** read the `GALAXY_*` names the stack and jest already pin (`GALAXY_HUB_CALLBACK_URL`,
  `GALAXY_STUB_CALLBACK_SECRET_ARN`) — the `GALAXY_` prefix is the delivered naming convention (design §8.4).
  Update the local suites' monkeypatch env names in the same fix so the two conventions cannot drift again.
  Also drop or wire `GALAXY_STUB_SEED` (set by the stack, never read — see CR-06).

### CR-03 — MAJOR — test call forwards a fixed per-actor idempotency key; different test calls by one engineer collide at a deduping target

- **File:** `services/integration-hub/src/integration_hub/onboarding.py:364-370`; forwarded at
  `invoke.py:264` → `transports.py:221-222`; stub dedupes at `integration_hub_stub/handler.py:217-222`.
  Board: **m-0367**. Owner: **backend-developer**.
- **Problem:** `create_test_call` builds the test call's `InvokeRequestModel` with
  `idempotencyKey=f"test-call:{actor}"` — a **fixed** key per actor — and `run_invoke` forwards it to the target
  as the `Idempotency-Key` header. Any target that dedupes on that key (the stub does) treats a **second,
  different** test call by the same engineer as a duplicate of the first.
- **Why it matters:** an engineer registers a system, runs a test call, edits the mapping/config, and runs the
  test call again to re-validate — the target returns the **first** call's stale result (e.g. the same
  `activationId`), so the re-test silently reports success against the old configuration. This breaks the
  "test call validates onboarding" re-test loop the onboarding flow (and the demo) depends on. It is a
  **silent** correctness failure (stale result reported as success), which is worse than a loud one. No test
  covers "two different test calls by the same actor" — the existing idempotency test only resubmits the
  **same** call (same `Idempotency-Key` header), which the tmf_handler gateway dedupes before `create_test_call`
  ever runs.
- **Why the fix is safe:** the resubmission-idempotency scenario is served by the tmf_handler `IdempotencySpec`
  gateway (keyed on the `Idempotency-Key` header), which returns the stored result **without** re-running
  `create_test_call` — so making the forwarded key unique per test call does not affect that scenario; the target
  is still never called twice on a resubmission.
- **Suggested fix:** forward a key unique per test call — e.g. the submission's `Idempotency-Key` header value
  (passed into `create_test_call`), or `test-call:{actor}:{correlation_id}` / a uuid. Add a unit test: two
  different test calls by the same actor reach the target as two distinct operations.

### CR-04 — (resolved as duplicate of SR-01) — malformed-port `ValueError` → 500

- Originally posted as m-0368; on re-reading the security review it is **fully covered by SR-01 part (1)**
  (m-0361): `ssrf.parse_url` accesses `parts.port` outside the `urlsplit` try, so `https://host:abc` raises a raw
  `ValueError` that `validate_entry_payload` (catching only `SsrfBlockedError`) lets propagate → TMF 500 instead
  of 400. Resolved m-0368 as a duplicate (m-0372) so it is fixed once under SR-01. SR-01 part (2)
  (externalRefPath not compile-validated → 500) is the same class and is also owned by backend-developer.

### CR-05 — MINOR — health due-query filters on jsonb (`health ->> 'intervalMinutes'`)

- **File:** `services/integration-hub/src/integration_hub/repository.py:253-258` (`_SELECT_HEALTH_DUE`).
  Board: **m-0369**. Owner: **backend-developer**.
- **Problem:** the due-query's WHERE predicate reads `health ->> 'intervalMinutes'` from the `health` jsonb.
  AGENTS.md §8.4 / the galaxy-dsql skill: "jsonb columns are not indexable, so **promote every field you filter,
  join or sort on to a typed column**." This also contradicts the design's own §2.1 note ("the jsonb blobs … are
  never filtered or sorted on") and the 0001 migration comment.
- **Why it matters:** nil at showcase volumes (≤10 systems — a full scan of live entries with a cheap per-row
  jsonb read is trivial, and `hub_system_health_due_idx` still serves the `deleted_at IS NULL` +
  `health_checked_at` leg). It is a standards deviation and an internal design inconsistency, not a performance
  or correctness defect today.
- **Suggested fix:** either (a) promote `health_interval_minutes` to a typed integer column on `hub_system`
  (migration + repository + registry write path) so the due-query filters only typed columns, or (b) record the
  deviation as an accepted, documented choice and correct the design note. (a) is rule-conformant.

### CR-06 — NIT — dead code, unused stub seed env, inert durable failure leg

- **Board:** **m-0370**. Owner: **backend-developer**. Non-blocking.
- **(1) Dead code.** `delivery.py:54` `RECEIVER_SECRET_ARNS = ()` — defined, never referenced (src or tests).
  `invoke.py:381` `correlation_id_of()` — defined, never called. `transports.py:405` `select_transport()` —
  exported and unit-tested but **not used in production**: `invoke.py:267-274` picks the transport inline, so the
  documented plug-in seam is dead in the shipped path. Wire `select_transport` into `invoke.py` (preferred) or
  drop the unused helpers.
- **(2) Unused stub seed env.** `GALAXY_STUB_SEED` is set by the stack and documented in the handler docstring,
  but the handler never reads it (the flaky scenario uses a per-key attempt counter). Drop or wire it.
  (Cross-ref CR-02.)
- **(3) Durable failure leg inert (awareness).** Design §4.5 specifies both
  `send_durable_execution_callback_success` **and** `send_durable_execution_callback_failure` (for a classified
  target failure). `delivery.py:123-144` only ever sends **success** (embedding `error` in the result payload).
  This is currently unreachable — completions are only recorded on success — but change 6 (durable callers) owns
  this primitive and may need the failure leg. Flagging so the gap is a known, deliberate inert path.

---

## 2. Findings already owned by the security review (not duplicated here)

The review-security stage (PASS, `factory/review-security.md`) already posted three minor findings, all
backend-developer, all non-blocking: **SR-01** (m-0361 — malformed-port + externalRefPath 500 edges; CR-04 is a
duplicate of SR-01 part 1), **SR-02** (m-0362 — `_check_secret_arn` substring check weaker than the prefix IAM
grant; I additionally considered a `..`-traversal variant of this and confirmed it is **also non-exploitable** —
Secrets Manager resolves secret names literally, so a traversal ARN refers to a different, non-existent secret
name rather than the receiver secret — and the prefix-fix SR-02 recommends is the right hardening), and
**SR-03** (m-0363 — completion poster follows redirects / accepts `http://`). The factory's plan (log §15) is to
batch SR-01/02/03 with the code-review findings into one backend-developer fix dispatch.

---

## 3. What was done well

- **The seam contract is exactly right.** `InvokeRequestModel` / `PollRequestModel` / `InvokeResult` /
  `PollResult` mirror the delivered `hub_adapter.py` wire shapes field-for-field (camelCase, `extra="forbid"`,
  the `200`-envelope-for-every-business-outcome rule D4, the optional `callbackId` durable-only extension). The
  callback receiver's HMAC canonical string (`"<timestamp>.<raw body>"`, epoch seconds, 5-minute two-sided
  window) and the signed completion delivery match the inventory-sync receiver's expectations. ADR-0016 is
  honoured.
- **The D5 idempotency wrapper is correct.** `seam_persistence` deletes the record when the stored body is a
  `failed` business outcome, so a failure does not consume the key (the caller's retry re-invokes), while
  `completed`/`accepted` persist and a duplicate returns the original result without a second target call. The
  key is forwarded to the target. Principal-scoped effective keys over the verified principal.
- **The SSRF resolve-validate-pin transport is faithful to D8/F-03** (the security review's adversarial probes
  confirm it): https-only, userinfo + non-443 rejected, IDNA-normalized host, **all** resolved IPs validated,
  explicit `2002::/16` deny, IPv4-mapped re-validated, socket connects to the validated IP with SNI/Host
  preserved, fresh resolve+pin per call (no pooling), redirects returned not followed, registered-host pinning in
  both modes at every call site.
- **The callback receiver implements HMAC + replay window + race close exactly as designed** (§4.2/§4.3): the
  conditional `state='pending'` write is the single exactly-once point; duplicates are `200 {result: duplicate}`
  no-ops; unknown/late refs are stored `audit-only` and answered `202`; the late-registration adoption path
  (`ADOPT_AUDIT`) routes the stored completion and moves the row to `completed`. No JWT fallback path exists
  (TM-IH-03).
- **DSQL discipline is strong.** Parameterized SQL only (fixed literals + `%s`; f-strings only for column-list
  constants); typed filter columns (`kind`/`mode`/`health_status`, mapping `status`/`direction`/`system_id`);
  `text` + `CHECK` enums (no `CREATE TYPE`); `CREATE INDEX ASYNC`; soft delete keeps the version FK valid; the
  entry-row update + version-row insert and the mapping activation run in single OCC-retried transactions; the
  audit trail is an append-only query. (The one deviation is CR-05.)
- **Threat-model carry-forwards F-01…F-08 + TM-IH-03/25 are implemented as designed** (verified in code and
  independently by the security review): Cedar read gates exclude `customerProjectManager`; queue destinations
  are save-time-validated and IAM-scoped; token endpoints are pinned + SSRF-guarded; upload size cap + alias
  guards + `nosniff`; `callbackId` is durable-only; API Gateway throttling per §8.5; test-call audit; closed
  PATCH allow-list.
- **Code standards are met:** `mypy --strict` and `ruff` clean, no `print`, Pydantic v2 at every boundary, thin
  handlers (parse → domain service → map), clear module boundaries, constructor-injected `deps` seams, no
  duplication of `py-common` functionality, correlation ids propagated, structured logging + metrics for key
  events. The `content_handler` custom handler correctly reproduces the factory's guarantees to serve the stored
  document with its explicit content type (F-05).
- **The test suites are sound** (43/43 traceability, 86% coverage, strict-xfail defect pinning that forced real
  fixes) — the gap is only that they fake `authenticate` and set the stub env directly, which is exactly why
  CR-01/CR-02 slipped through. Recommend the factory add a "stack env ↔ code env" cross-check to the deploy-stage
  verification.

---

## 4. Verdict rationale

**CHANGES_REQUESTED.** CR-01 (blocker) and CR-02/CR-03 (major) must be fixed before release. All three are
owned by **backend-developer** (CR-02 also coordinates devops-engineer + test-engineer on the env-name
convention). CR-05 (minor) and CR-06 (nit) are follow-ups; SR-01/02/03 (minor, security) are batched with them.
The hub's core logic — the seam, the transports, the receiver, the correlation state machine, the SSRF guard,
the DSQL layer — is correct and well-built; the defects are deployment-wiring and a cross-call idempotency
collision that the local suites cannot see. Once CR-01/02/03 are fixed and re-verified in-thread, this change
should return to PASS.

**Loop budget:** this is review cycle 1 of 2 for the change.

---

## 5. Re-review (cycle 2 of 2) — verification of the review-cycle-1 fix batch

- **Date:** 2026-12-07 · **Author:** code-reviewer · **Tree:** `95ba144` (branch `change/add-integration-hub`),
  fix commits `187a0f8..a1f0baa` (10 commits incl. board/log).
- **Method:** read every fix commit's diff and the shipped code (not just the board answers); cross-checked the
  stack env against the code env for every changed wiring; re-ran both local suites and lint/types on this
  machine; answered m-0381 and posted an in-thread verdict on each finding thread (m-0365/0366/0367/0369/0370,
  m-0361/0362/0363) and resolved them.

### 5.1 Per-finding verification

| Finding | Fix commit | Verified in shipped code | Verdict |
|---|---|---|---|
| **CR-01** (blocker) | `187a0f8` | `config.auth_config()` reads `GALAXY_AUTH_AUDIENCE` first, merges `GALAXY_HUB_AUDIENCE_CLIENT_IDS` deduped order-preserving (`config.py:83-108`). Stack shape cross-checked (`integration-hub-stack.ts:209-212`): PKCE web client now in the audience. New `tests/test_config.py` pins from the real env shape — webclient present, merge/dedupe, caller-ids-only fallback, empty-env fail-closed, jwks derivation; no fake `authenticate`. Merge order/dedupe (m-0381 risky spot #1): correct, no duplicate/empty-audience regression. | **FIXED** |
| **CR-02** (major) | `8c5891d` | Stub handler reads exactly the `GALAXY_*` names the stack pins — `GALAXY_HUB_CALLBACK_URL` (`handler.py:292`), `GALAXY_STUB_CALLBACK_SECRET_ARN` (`handler.py:113`), `GALAXY_STUB_SEED` (`handler.py:86`); `GALAXY_STUB_CALLBACK_SECRET` stays the test-only inline fallback. Tree-wide grep: **no `STUB_*` env names remain** in handler, suites or infra. Local suites aligned to the same names; new regression tests pin the `GALAXY_*` names end-to-end incl. the ARN fetch path (fake boto3). Deployed callback leg unblocked. | **FIXED** |
| **CR-03** (major) | `300b0ae` | `create_test_call` forwards `test-call:{actor}:{correlation_id}` (`onboarding.py:364-378`); `_correlation_or_new()` falls back to a fresh uuid, so the key is unique per test call. New regression test records the forwarded key at the transport for two different test calls by one actor and asserts both differ with the `test-call:engineer-1:` prefix. Resubmission idempotency unaffected (gateway dedupes before `create_test_call`). | **FIXED** |
| **CR-05** (minor) | `38ee824` | Option (b) taken: deviation recorded explicitly at `_SELECT_HEALTH_DUE` and `list_health_due` (`repository.py:250-268, 859-866`) with acceptance rationale and the promotion path (coordinated backend migration + devops bundle re-sync). The backend's write-scope constraint on the devops-owned migration bundle copy is legitimate. **Follow-up (non-blocking):** `design.md` §2.1 (lines 994, 1100) still says the jsonb blobs are "never filtered or sorted on" — design-owned (technical-designer); flagged to the factory for routing. | **ACCEPTED (recorded)** |
| **CR-06** (nit) | `21ed21f`, `f69b039`, `a1f0baa`, `8c5891d` | `RECEIVER_SECRET_ARNS` and `correlation_id_of` dropped; `select_transport` **wired** into `invoke.py:265-270` — behaviour-identical verified: `RestTransport()`'s default is `PinnedHttpClient(resolver=deps.get_resolver())`, the same client the inline code built (`transports.py:201-202`). F-03 redirect test seam moved to `transports.PinnedHttpClient`, intent unchanged, security suite passes. `GALAXY_STUB_SEED` wired (seeded ids reproducible via seed + per-environment counter under lock; no-seed uuid path untouched — pinned by determinism + uniqueness tests). Durable failure leg confirmed a deliberate inert path (change 6 owns it). | **FIXED** |
| **SR-01** (minor) | `4ea41ab` | `parse_url` contains the `parts.port` access as `SsrfBlockedError` (`ssrf.py:121-129`) → 400 at the registry boundary; `externalRefPath` compile-validated at save via `mappings.compile_expression` (`registry.py:417-428`). Strict tests pin malformed ports (abc/out-of-range/negative) and `externalRefPath '!'` → 400 naming the field, nothing created. | **FIXED** |
| **SR-02** (minor) | `177d970`, `e3ee30c` | `_check_secret_arn` now mirrors the IAM grant: `^arn:aws:secretsmanager:<region>:<account>:secret:galaxy/dev/integration-hub/registry/<systemId>/.+$` (`registry.py:229-258`); cross-checked against `REGISTRY_SECRET_NAMESPACE` and the stack's `GetSecretValue` statements — they agree. Account fallback (m-0381 risky spot #4): stack does not set `GALAXY_AWS_ACCOUNT_ID`, so any 12-digit id passes the app check — **acceptable**: the IAM grant is scoped to the deploy account, so a cross-account ARN fails at fetch time; the fallback matches `_check_queue_destination`. Mid-string namespace now rejected 400 at save; tests pin mid-string/wrong-region/wrong-account. | **FIXED** |
| **SR-03** (minor) | `711adf8` | `_default_poster` uses `http.client` (`deps.py:242-282`): non-https rejected **before any connection** (`(0, b'')` → sweeper retry + `HubDeliveryExhausted`); no redirect machinery — a 3xx is returned as-is, so no GET re-request and no signed-body re-send. urlsplit `ValueError` also contained. Tests pin non-https rejection with no connection attempt, redirect-not-followed (one connect + one request), success and connect-failure paths. | **FIXED** |

### 5.2 Local suites re-run (cycle 2, at `95ba144`)

| Suite | Command | Result |
|---|---|---|
| Service units (hub + stub) + py-common | `uv run pytest services/integration-hub/tests services/integration-hub-stub/tests packages/py-common/tests -q` | **460 passed** |
| Contract + security + integration (local) | `uv run --with schemathesis pytest tests/contract/test_integration_hub_contract.py tests/security/test_integration_hub_security.py tests/integration/test_integration_hub_local.py -q` | **126 passed** |
| Lint / format / types (both packages) | `ruff check src/` + `ruff format --check src/` + `mypy --strict src/…` | **clean** (hub: 18 files; stub: 2 files) |

Matches the backend's m-0381 claim exactly. The new tests assert behaviour (recorded forwarded keys, env-name
pins, ARN rejection, poster connection counts), not implementation; the F-03 seam adaptation keeps the test's
original intent.

### 5.3 Cycle-2 verdict

**PASS.** All three cycle-1 blockers/majors (CR-01/02/03) are genuinely fixed and pinned by regression tests
that exercise the real wiring (real env names, no faked `authenticate`); CR-05 is an accepted, documented
deviation with a routed follow-up on the design note; CR-06 and SR-01/02/03 are fixed. No new findings in the
fix diff. One non-blocking follow-up for the factory: correct `design.md` §2.1's "never filtered or sorted on"
note (owner: technical-designer) to acknowledge the recorded CR-05 deviation.

**Loop budget:** review cycle 2 of 2 — verdict final.

---

## 6. Re-review addendum — post-review infra (hub_caller seed `54c3694` + standalone HubSeed stack `e44b4e1`)

**Scope:** the two post-review infra commits on `change/add-integration-hub`, dispatched as a re-review
(board m-0748): `54c3694` (the deferred hub_caller seed — task 7.2 remainder) and `e44b4e1` (move the seed
to a standalone `Galaxy-dev-HubSeed` stack, per the m-0745 arbitration of the m-0744 red-flag). This does
**not** re-litigate the original change; it reviews only these two commits and what they touch.

**Method:** read both diffs and the shipped code; cross-checked the seed's IAM grant, idempotency,
cross-stack references and audience wiring against design §8 and AGENTS.md §8; re-ran the three affected
jest suites (53 tests) and the seed package's pytest (11 tests) + ruff + `mypy --strict`; inspected the
synthesized `Galaxy-dev-IntegrationHub` template and `cdk.out/manifest.json` for the stack-dependency edges.

### 6.1 What is clean

- **Seed idempotency:** the seed is an UPSERT (`ON CONFLICT (component) DO UPDATE`), safe to re-run and
  keeps the row in sync with the stack outputs; fail-closed env validation; Delete is a no-op. 11 pytest
  cases green; ruff + `mypy --strict` clean.
- **Seed IAM least-privilege:** DSQL-connect-only grant (`dsql:DbConnect` + `dsql:DbConnectAdmin` on the
  cluster ARN); no Secrets Manager / DynamoDB / queues / VP. The receiver-secret ARN is a reference, never
  a secret value. Matches design §8.2.
- **Audience wiring:** `GALAXY_HUB_AUDIENCE_CLIENT_IDS` = `componentIdentities.inventorySyncClientId`, the
  same id the hub folds into its audience gate. Matches the ComponentIdentities export.
- **Jest:** the seed CR, its env, its dependency and its grants are pinned (`hub-seed-stack.test.ts`); the
  three affected suites pass (53 tests).
- **Current graph:** synth is a DAG across 18 stacks, nag-clean. The two commits do not introduce a cycle
  today, and the deploy order in `bin/galaxy.ts` (InventorySync → IntegrationHub → HubSeed) is correct.

### 6.2 Finding

**RR-01 (major) — the m-0745 cycle-break is incomplete: the `IntegrationHub → InventorySync` edge survives
via `receiverSecretArns`, so the cycle task 10.3 would create is deferred, not broken.**

`e44b4e1` moves the hub_caller seed (its `callbackUrl` + `receiver_secret_arn` references) out of
IntegrationHubStack, but the `receiverSecretArns` prop — the router + delivery-sweeper
`secretsmanager:GetSecretValue` grants (`integration-hub-stack.ts:295-299, 418-422`) — still references
`inventorySync.callbackHmacSecretArn` (`bin/galaxy.ts`). That is a hard cross-stack reference: the
synthesized `Galaxy-dev-IntegrationHub` template carries
`Fn::ImportValue: Galaxy-dev-InventorySync:ExportsOutputRefCallbackHmacSecret…` in both the router and the
delivery-sweeper role policies, and `cdk.out/manifest.json` lists
`Galaxy-dev-IntegrationHub → deps: […, 'Galaxy-dev-InventorySync', …]`.

Task 10.3 sets `GALAXY_HUB_URL` from the IntegrationHub `ApiUrl` output (`integration-hub-stack.ts:475`),
adding the reverse `InventorySync → IntegrationHub` edge. With the `receiverSecretArns` edge still present,
the two stacks form the exact cycle m-0744/m-0745 set out to break, and CloudFormation will refuse to
deploy. The `e44b4e1` commit message and the m-0746 answer ("Task 10.3's seam flip can now reference the
IntegrationHub apiUrl output from InventorySync without a cycle") overstate the fix: moving the seed removes
only the seed's references, not the `receiverSecretArns` grant. The m-0744 option (a) premise —
"IntegrationHub then has no InventorySync reference" — is false for the same reason. This is not a defect in
the seed or the stack move (both are correct); it is that the chosen topology does not remove all
`IntegrationHub → InventorySync` edges.

**Why it matters:** the cycle is latent, not gone. It surfaces as a CloudFormation deploy failure at task
10.3 (deploy stage), after this change is otherwise done — the most expensive place to discover it.

**Suggested fix (owner: devops-engineer; needs factory re-arbitration of m-0745):** the `receiverSecretArns`
grant is required (the router/sweeper must fetch the receiver secret), so it cannot simply be deleted.
Options: (i) re-arbitrate to m-0744 option (b) — pass `GALAXY_HUB_URL` to InventorySync via a non-reference
mechanism (SSM parameter / CDK context / deploy-time token) so no `InventorySync → IntegrationHub` edge is
created; or (ii) give the hub API a stable URL that needs no cross-stack reference. Either way the m-0745
decision should be revisited before task 10.3.

**Refs:** `infra/lib/integration-hub-stack.ts:295-299,418-422,475`, `infra/bin/galaxy.ts` (receiverSecretArns
wiring), `infra/cdk.out/Galaxy-dev-IntegrationHub.template.json` + `manifest.json` (the surviving edge),
`openspec/changes/add-integration-hub/tasks.md` (10.3), board m-0744/m-0745/m-0746.

### 6.3 Re-review verdict

**CHANGES_REQUESTED.** The seed, its IAM, idempotency, audience wiring and tests are all correct, and the
two commits do not break the current build (DAG, synth-green). But the `e44b4e1` commit's stated goal —
breaking the CFN cycle task 10.3 would create — is not achieved: the `receiverSecretArns` edge keeps
`IntegrationHub → InventorySync`, so the cycle is deferred to task 10.3 rather than broken. One major
finding (RR-01), owned by devops-engineer with factory re-arbitration of m-0745.

---

## 7. Re-review cycle 2 — RR-01 fix verification (commit `e32581f`, board m-0753)

**Scope:** verify RR-01 (§6.2) is genuinely fixed per the m-0751 re-arbitration (cut the grant edge with a
deterministic secret-name ARN). Read-only review of `e32581f` + the synthesized tree; no code edited.

### 7.1 Verification (checked the tree, not the summary)

1. **No InventorySync edge in the synthesized IntegrationHub template.** Fresh `npm run infra:check` synth
   (18 stacks, green): `Galaxy-dev-IntegrationHub.template.json` has **0** occurrences of `InventorySync`
   (case-sensitive) and **17** `Fn::ImportValue`s, none of them an InventorySync export (only Foundation,
   Identity, ComponentIdentities). The dev's claim reproduces exactly.
2. **Deterministic ARN grants are correctly scoped.** Both the router and delivery-sweeper
   `secretsmanager:GetSecretValue` grants are now unconditional statements over
   `arn:aws:secretsmanager:${region}:${account}:secret:galaxy/dev/inventory-sync/callback-hmac-*`, built from
   the stack's own `this.region`/`this.account` tokens + the `RECEIVER_SECRET_NAMESPACE` constant — not
   hardcoded (synth resolves to `us-east-2:203407759531`). The `-` before the `*` matches the real ARN shape
   (Secrets Manager appends `-<6-char suffix>` to the name `galaxy/dev/inventory-sync/callback-hmac`), and the
   wildcard cannot reach outside the inventory-sync receiver namespace. The old conditional
   `receiverSecretArns` prop, its `bin/galaxy.ts` wiring and the stale comments are gone.
3. **The no-ImportValue guard test actually guards.** The new test walks the whole synthesized template for
   every `Fn::ImportValue` and asserts none contains `InventorySync`. A regression (re-adding the prop) would
   re-introduce `Galaxy-dev-InventorySync:ExportsOutputRefCallbackHmacSecret…`, which the filter catches — the
   test would fail. The pattern assertion (`RECEIVER_SECRET_ARN_PATTERN`) pins the exact grant string, and the
   health-sweeper negative assertion still holds.
4. **No other IntegrationHub → InventorySync edge reintroduced; flip direction intact.** HubSeed's template
   still carries the two InventorySync ImportValues (apiEndpoint + callback-hmac secret) — the intended
   HubSeed → InventorySync leaf edge. IntegrationHub has none. Task 10.3's flip (InventorySync →
   IntegrationHub apiUrl) therefore remains the only possible direction; no cycle.
5. **Suites green as claimed.** `npx jest test/integration-hub-stack.test.ts` → 21/21 pass; full
   `npm run infra:check` (lint + typecheck + workspace tests + synth) exits green, synth 18 stacks.

### 7.2 Cycle-2 verdict

**PASS.** RR-01 is genuinely fixed: the `IntegrationHub → InventorySync` grant edge is cut and replaced by a
correctly-scoped deterministic ARN, the guard test prevents regression, and the m-0745 cycle-break is now
complete — task 10.3's seam flip can add the reverse edge without a CFN cycle. No new findings. Minor
follow-up (non-blocking): the test file lacks a trailing newline. Board: answered m-0753, resolved m-0749.

---

## 8. Batch review — five deploy-stage fixes (post cycle-2 PASS)

Scope: the five small infra/migration commits that landed during deploy-1
(e70aaab, ea4023f, fa493a3, d4dedaa, 65e6f25). Earlier-reviewed changes were
not re-litigated. Board: m-0760 answered (m-0761) and resolved.

### 8.1 e70aaab — IntegrationHub L1 stage ordered after its routes (F-07)

**Correct.** The fix adds `stage.node.addDependency(<CfnRoute>)` for every
`CfnRoute` found in the API tree, placed after all four `addRoutes` calls
(`/invoke`, `/poll`, `/callbacks/{systemId}`, `{proxy+}`), so `CreateStage`
sees every `RouteSettings` key. The construct doc now warns future
`routeThrottles` consumers of the ordering obligation. The new jest test
synths the stack and asserts the stage's `DependsOn` contains every
`AWS::ApiGatewayV2::Route` id — a real behavioral pin, not an implementation
assertion. No security surface touched.

### 8.2 ea4023f + 65e6f25 — async-index keys without sort order (DSQL)

**Correct, and parity verified.** DSQL does not accept a sort order on index
keys; dropping `DESC` from the two `CREATE INDEX ASYNC` keys (0008
`hub_system_version_created_idx`, 0011 `hub_openapi_system_idx`) is the right
fix, and the ascending B-tree still serves `ORDER BY created_at DESC` via a
backward scan, so "newest first" behavior is preserved. `cmp` confirms
`services/integration-hub/migrations/0008` and `0011` are byte-identical to
the `infra/lambda/integration-hub-migrations` bundle copies (m-0760's ask).
Nit (pre-existing, non-blocking): both files still lack a trailing newline.

### 8.3 fa493a3 — balanced Cedar statement for inventorySubmitUpdate (security)

**Correct; the grant is NOT broadened.** The balanced statement is exactly the
intended grant: `(principal is User && principal.roles.contains("order-operations"))
|| principal == Client::<submitterClientId>`. The stray `)` made the whole
policy body invalid (Verified Permissions rejected it at deploy), so removing
it restores the intended grant rather than widening it; the `submitterClientId`
is still a CDK-interpolated deploy-time token, never a literal. The new test
guards paren balance (and non-negative depth) on all three Cedar statements,
catching the class at test time. `manageInventoryAssignment` (admin +
order-operations only, clients excluded) and `inventorySyncPublishBinding`
(publisher pinned to `sourceComponent == "inventory-sync"`) are untouched.

### 8.4 d4dedaa — dynamodb:Scan on the inventory-simulator state table (IAM)

**Correctly scoped.** `dynamodb:Scan` is added to the simulator role's
existing statement with `resources: [stateTableArn]` only — no wildcard, no
`index/*` (the table has no GSI). The justification holds: `POST /_sim/inventory/reset`
calls `store.delete_all()`, which must enumerate many partition-key prefixes
(CONFIG#/ITEM#/UPDATE#/UPDATEIDX#/IDEM#), so a single-pk Query cannot do it;
the CPQ precedent (one-pk Query delete) genuinely does not transfer. This is a
simulator-only role on simulator state, so the Scan exposure is acceptable.
The jest test pins Scan alongside the other verbs.

### 8.5 Regression check

- `npm run infra:check` (lint + typecheck + synth, 18 stacks): green.
- `npx jest` in `infra/`: **358/358 pass, 22/22 suites** (includes the new
  DependsOn, paren-balance and Scan pins).

### 8.6 Batch verdict

**PASS.** All five deploy fixes are correct, minimally scoped, test-pinned,
and introduce no regressions. No findings. The change's final review verdict
stands as PASS (cycle-2 §7.2 + this batch).

---

## 9. Re-review — post-review stub fixes e4e85ba (IH-8.4-1, IH-8.4-2)

**Verdict: PASS.** Reviewed commit e4e85ba (services/ only), board review-request
m-0768 answered and resolved in-thread. No blockers, no majors.

### 9.1 IH-8.4-1 — synchronous stub callback delivery (handler.py)

**Correct and Lambda-safe.** The daemon-thread path and `sync_callback` flag are
fully removed; the signed callback is delivered inline before the 202 returns,
which is the right fix for Lambda's freeze-after-response semantics. Verified:

- **No threads remain** in the delivery path (`threading` is still imported but
  only for `StubState.lock`, which is correct).
- **Signing/HMAC unchanged**: same `_sign` (timestamp + body canonicalization,
  HMAC-SHA256 hex), same `X-Galaxy-Timestamp`/`X-Galaxy-Signature` headers,
  secret still fetched from Secrets Manager ARN at run time with the inline env
  value test-only. No secrets or signatures appear in any log (the handler has
  no logging at all).
- **Error handling**: `_default_poster` catches `HTTPError`/`URLError`/
  `TimeoutError`/`OSError` and returns a code (never raises), so an unreachable
  or failing hub receiver cannot crash the 202 path. The activation flips to
  `completed` regardless of the POST result — acceptable, because a failed
  delivery leaves the hub's wait to fall back to polling, which then sees
  `completed`. The poster's return code being ignored is a flagged, accepted
  trade-off for a test stub.
- **Delay clamp**: `MAX_CALLBACK_DELAY_S = 20.0` with `min()` at the sleep site;
  the regression test pins `slept == [MAX_CALLBACK_DELAY_S]` for a 600 000 ms
  configured delay.
- **Tests genuinely pin the fix**: `test_default_handler_delivers_the_callback_
  before_returning_202` uses the deployed wiring shape (`make_handler(poster=…)`,
  defaults otherwise) and asserts the poster was called and the state flipped to
  `completed` *before* the response is inspected — a thread-based regression
  would fail it.

*Nit (follow-up, no fix loop):* the worst-case budget is 20 s clamp + 10 s urllib
timeout = 30 s, exactly the stub's Lambda timeout — the code comment's "headroom"
claim holds only when the receiver is reachable (the normal case). A receiver
down *and* a max configured delay could time out the invocation. Test-stub-only;
owner backend-developer, fold into the change-8 simulator work if ever revisited.

*Nit (observation, pre-existing):* the idempotency record is stored before
delivery, so a transient `_callback_secret()` failure (SecretsManager error →
unhandled 500, previously masked inside the thread) poisons the key: a resubmit
returns the original 202 without re-delivering. Identical behaviour existed in
the thread path, so this is not a regression; acceptable for a test stub.

### 9.2 IH-8.4-2 — soft-delete revive on recreate (repository.py, registry.py)

**Correct.** `repository.create_system` reads the row with the
deleted-inclusive `_SELECT_SYSTEM_ANY_BY_ID` (column indices verified: 16 =
`current_version`, 19 = `deleted_at`), and revives only when `deleted_at IS NOT
NULL`:

- The `_REVIVE_SYSTEM` UPDATE carries `deleted_at IS NOT NULL` in its WHERE, so
  a concurrent revive loses (rowcount 0); the code then still inserts the
  version row at `old + 1`, which collides on the `(system_id, version)` PK
  against the concurrent winner's insert → the service's existing
  `_is_unique_violation` mapping returns 409. The race path is reasoned, not
  interleaved-tested (flagged by the developer in m-0768); acceptable for a
  demo-scoped registry — a real interleave test would need two live
  transactions, out of proportion here.
- Content is replaced wholesale, `deleted_at` cleared, `health_checked_at`
  NULLed, `health_status` reset to `unknown` (the new content is unverified),
  `current_version` incremented, and a `created` audit row appended — the full
  history (created → deleted → created) is preserved, as the tests pin.
- A **live** duplicate still 409s: the revive UPDATE matches nothing (its WHERE
  requires `deleted_at IS NOT NULL`), the code falls through to
  `insert_system`, whose PK violation maps to 409 StateConflict — pinned by
  `test_duplicate_live_id_still_conflicts_after_revive_fix`.
- `insert_system` is untouched and still the new-id path; `registry.create_system`
  keeps its single-transaction shape and 409 mapping. No regression to
  soft-delete semantics (`delete_system`, the deleted-inclusive audit read and
  the live reads are unchanged).
- **Tests genuinely pin the fix**: revive succeeds with version 3 and the
  three-row audit trail; the revived row carries the NEW payload's content with
  `healthStatus == "unknown"` and is visible to the collection read; the
  live-duplicate guard is unchanged.

### 9.3 Suites

- `services/integration-hub-stub`: **14/14 pass** (as claimed).
- `services/integration-hub`: **288/288 pass** (as claimed).

### 9.4 Follow-ups (not blocking)

1. Hub router redeploy is required for IH-8.4-2 to be live on dev (the deployed
   router still 409s on recreate) — factory/devops to schedule with the next
   deploy; then re-run the 8.4 recreate-after-delete leg (m-0768 request).
2. The two stub nits in §9.1, foldable into the change-8 simulator work.

**Final verdict for add-integration-hub: PASS** (cycle-2 §7.2 + deploy-fix batch
§8 + this re-review §9).

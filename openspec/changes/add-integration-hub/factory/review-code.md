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
  window) and the signed completion delivery match the inventory-sync receiver's expectations. ADR-0011 is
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

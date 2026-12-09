# Security review: add-party-account

Mode: `code` (post-test). Reviewer: security-reviewer. Run: 2026-12-07, on
branch `change/add-party-account` at git f6efa6d (review scope: the change's
commits 767606c..f6efa6d — `services/party-account/**`,
`simulators/party/**`, `infra/lib/party-account-stack.ts`,
`infra/lib/party-simulator-stack.ts`, `contracts/openapi/party-account.yaml`,
`contracts/openapi/simulators/party.yaml`, `tests/security/`,
`tests/contract/`, `tests/integration/`).

Baseline: AGENTS.md §7/§8.6 and `factory/threat-model.md` (re-run cycle 1,
verdict PASS; TM-PA-01/02/03 verified fixed in 3c65294; TM-PA-04 minor,
documentation-only).

## Verdict: **PASS**

No blocker or major finding. One **minor** finding (SEC-PA-01, board m-0344,
owner backend-developer, non-blocking) and three no-action observations. Every
threat-model mitigation the exit criteria name is **verified present in the
shipped code** (evidence per item below). All suites re-run green during this
review (unit 166, simulator 38, contract 59/59 with schemathesis, security
24+1 skip / 25 with cedarpy, infra jest 49, `cdk synth` cdk-nag clean on both
new stacks).

## 1. Threat-model mitigations verified in the shipped code

| Mitigation | Verified? | Evidence (file:line / test) |
|---|---|---|
| **TM-PA-01 — per-item IDOR gate on `resolveReferenceByExternalId` + named-Client permit** | **Yes** | `services/party-account/src/party_account/resolution.py:213-265` — all three resource types load the row then make the **per-item** `readPartyData` decision (`reads._authorize_item`, `resource=PartyRecord`, `target_customer` = the item's customer external id); an unassigned PM is denied by Cedar → TMF 403 with **no item data** (the fail-closed `galaxy_common.policy.authorize` raises before any resource is built). Stack: `infra/lib/party-account-stack.ts:160-162` — `PartyResolveReferenceClient` is `permit(principal == Client::"${props.productOrderingM2mClientId}", …)` — a **named-Client pin, never a blanket `principal is Client`**; `adminFullAccess` (identity stack) requires `principal is User` and does not cover M2M. The product-ordering M2M client id is in `GALAXY_AUTH_AUDIENCE` (stack line 263) so its token passes audience validation before the decision. Tests: `tests/security/test_party_account_security.py` a_* (assigned PM allowed; unassigned PM 403 no item data; product-ordering M2M allowed; **any other Client denied**), incl. `test_real_cedar_named_client_permit_and_pm_scoping` (real Rust Cedar engine via cedarpy, 25/25) and the drift guard `test_cedar_policy_text_matches_the_stack`. |
| **TM-PA-02 — PM row-filter on collections + `resolvePartyContext` (no-leak)** | **Yes** | Collections: `reads.py:249-315` (`row_filter_applies` = non-admin **user** only; admins/M2M see all) + `repository.py:422-533` — the filter is pushed into SQL as `external_id/customer_external_id = ANY(%s)` with the assigned keys as **parameters** (ICA-09); a PM filtering by an unassigned customer is 403 (`_reject_unassigned_filter`, inside the row-filter branch — the test-3 fix). A PM with **zero** assignments gets `= ANY('{}')` → no rows (fail closed). `resolvePartyContext`: `resolution.py:97-106,138-153` — a User principal's resolution query is row-filtered (`repository.party_roles_by_external_ids/accounts_by_external_ids`, `repository.py:541-586`); an out-of-scope reference is reported `unresolvable` `notFound`, **indistinguishable from unknown** (`domain.match_reference`, `domain.py:175-210`) — no name/existence leak. Tests: b_* (incl. `test_b_not_found_indistinguishable_from_unknown`), c_* (collection row-filter, PM unassigned-filter 403, admin sees all, admin may filter by any customer). |
| **Role gates (`recordPartyInteraction` = orderOperations; `triggerReferenceSync` = admin)** | **Yes** | `interactions.py:168-181` and `sync_runs.py:169-182` — the sync REST entries make the Cedar decision **before** any work (deny → 403 + audit, no row/run); the cores (`record_interaction`, `trigger_reference_sync`) carry no gate and are called directly only by the queue path (the queue is the authorization boundary, T-12, accepted). Stack: `PartyRecordInteraction` / `PartyTriggerReferenceSync` statements (`party-account-stack.ts:150-156`). Tests: d_* (non-order-operations recording 403 no row; order-operations allowed; non-admin trigger 403 no run; admin allowed), real-Cedar leg included. |
| **Principal-scoped idempotency keys + queue-path dedupe (the reworded spec's intended security behavior, m-0336/m-0337)** | **Yes** | Sync REST: the three commands require `Idempotency-Key` (`IdempotencySpec(required=True)` — `resolution.py:200-205`, `interactions.py:209-214`, `sync_runs.py:232-237`); the delivered gateway scopes keys per principal (`galaxy_common.idempotency.resolve_principal`, verified-claims → `"anonymous"` fallback, never a caller-writable header). Queue path (TM-PA-03): `consumer.py:150-179` runs the **same** business cores through `IdempotencyGateway` with the **same handler names** as the REST entries; the consumer **retains `IDEMPOTENCY_TABLE_NAME`** (stack env line 400) and **all five idempotency verbs** (stack IAM lines 423-434) — a replayed/DLQ-redriven message cannot duplicate a side effect. Sync-REST and queue keys are principal-scoped per entry path and never collide (the intended isolation). Tests: f_* — `test_f_duplicate_queue_key_records_one_interaction`, `test_f_duplicate_queue_key_resolution_returns_original_result`, and the two `…_scoped_per_entry_path` isolation tests (all passing; the retired cross-path xfail is gone). |
| **Mass assignment** | **Yes** | The three TMF resources are **read-only** — the router exposes GET only on the TMF base paths (`router.py:105-119`); there is no TMF create/PATCH/delete surface, so no TMF PATCH to mass-assign (closed by construction, D2). Extension commands use **closed** Pydantic models (`extra="forbid"`: `PartyContextResolutionRequest`/`PartyContextReference` `resolution.py:64-80`, `PartyInteractionCreate` `interactions.py:63-73`, `SyncRunTrigger` `sync_runs.py:73-79`); unknown interaction type → 400 (`domain.validate_interaction_type`). Contract: `additionalProperties: false` on all three closed payloads **and now on `SyncRunTrigger`** (`contracts/openapi/party-account.yaml:1981-2000` — m-0324 closed in b03310f; verified). Simulator: closed create/update key sets (`party_simulator/domain.py:52-65`), `id`/`externalId` not mutable on update (`router.py:254-267`), closed config (`CONFIG_MUTABLE_KEYS`, all-or-nothing validation before the write). |
| **Injection (bound parameters)** | **Yes** | `repository.py` — every statement is a static SQL literal with `%s` placeholders; identifiers are never interpolated; the row-filters and `= ANY(<refs>)` lists are parameters (`list_*`, `*_by_external_ids`, `existing_party_roles`); paging `LIMIT %s OFFSET %s`; the outbox publish mark is the conditional `UPDATE … WHERE id = %s AND published_at IS NULL`. `fields=` is a **post-query projection** against frozenset allow-lists — it never reaches SQL text (`reads.py:190-241`). Query filters are validated (present-but-empty → 400, `reads.parse_filter`; trigger/status filters enum-checked, `sync_runs.py:189-196`). No `eval`/`exec`/JSONata/pickle/`yaml.load`/subprocess anywhere in the changed source (grep clean). Migrations are static DDL with typed columns + CHECK enums (DSQL rules honored). |
| **Secret hygiene (no secrets in code, logs, events, step results, responses)** | **Yes** | No durable executions in this change (N/A for step results). `m2m.py` — the client secret is read from Secrets Manager at run time (`galaxy/dev/party-account/m2m-client-secret`), the token-exchange error path names **only the exception type** (never echoes the request that carries the secret, `m2m.py:90-95`), the token is cached in memory only and never logged. `assert_no_secrets` guards every outbox write (py-common `OutboxWriter`, `events.py:74`). IAM: `GetSecretValue` scoped to the party-account secret path on API + consumer + sync (stack lines 314-319, 438-443, 506-511); the client **secret is never an env var** (jest asserts this). Repo grep for secret-shaped assignments: clean (only the test sentinel + the AKIA example inside the leak-guard test). Integration tests read demo secrets from Secrets Manager at run time (`tests/integration/test_party_account_dev.py:200-203`). Tests: e_* — sentinel secret absent from every log record/exception/response on the token-exchange failure path; outbox write rejects a secret-shaped attribute (`SecretLeakError`, no row written). |
| **SSRF on outbound calls** | **Yes** | Structurally absent: `source_client.py:72-96` — the base URL is fixed at construction from the `PARTY_SYSTEM_BASE_URL` **stack configuration** (D10); the class exposes no method that accepts a URL, so a caller-supplied URL can never reach the transport. The only other outbound call is the hub publish URL from stack config. Bounded connect/read timeouts (5 s/10 s); error paths name only the exception type/HTTP status. |
| **Callback/auth on the simulator control API** | **Yes** | No inbound callbacks exist in this change (design: none). The simulator **control** API (`/_sim/party/*`) is handler-side Cognito JWT (PKCE web-client audience) + the delivered `admin` role, fail closed (`party_simulator/router.py:98-113`; M2M clients rejected — different audience, `roles=()`). The **data** API is unauthenticated **by design** (D8 — vendor-style stand-in, seeded demo records only; accepted risk, threat-model §5). Tests: control-API 401/403/admin legs (scenarios 39-41). |
| **Auth on every route** | **Yes** | Every party-account route is a `tmf_handler` with `auth=auth_config()` (required-by-default; `tmf_handler` raises if neither `auth` nor `exempt` is supplied); the router's only unauthenticated answer is the unmatched-route TMF 404, which addresses no protected data (`router.py:151-177`). The sync Lambda has **no HTTP surface** (scheduler-invoked, IAM-only). The consumer is IAM-only (queue policy = authorization boundary, T-12 accepted). `exempt=True` appears **only** on the simulator's 12 data-API handlers (the reviewed D8 exception). |
| **Least-privilege IAM / cdk-nag** | **Yes** | Per-function grants match design §9: DSQL connect (admin DSQL role, the delivered ICA-12 pattern), VP `IsAuthorized` on the store's **actual ARN**, five idempotency verbs on the shared table (API + consumer only — the sync function carries **no** DynamoDB verbs), scoped `GetSecretValue`, SQS consume (queue + DLQ) on the consumer only, **no `SendMessage` grant anywhere** (T-12: future scoped grants only), SSL-only deny on the commands queue, scheduler invoke with a documented `:<name>:*` acknowledgment. `npx cdk synth Galaxy-dev-PartyAccount Galaxy-dev-PartySimulator` — **cdk-nag clean** (all suppressions carry written reasons: APIG4 handler-side auth, SQS4 internal DLQ, IAM4/IAM5 documented). Jest: 49 tests pass incl. the six-CfnPolicy assertions (m-0325 reconciled) and "the client SECRET is never an env var". |
| **Dependencies** | **Yes** | pip-audit: no known vulnerabilities (test-report §6; no dependency changes since). npm audit: 22 vulns (3 high) all in `tar` via the `@fission-ai/openspec` **dev tool** — pre-existing, lockfiles untouched by this change, `--force` remediation would downgrade the AGENTS.md-pinned OpenSpec 2.3.0; disposition recorded (same as add-product-ordering). No high/critical finding in shipped runtime code. |
| **Frontend / agents** | N/A | No frontend and no agents/MCP tools in this change (proposal scope). The T-13 forward obligation (untrusted tool output; writes traverse the role-gated APIs) is recorded in the threat model for roadmap change 12. |

## 2. Findings

| Id | Severity | Owner | File:line | Detail and fix guidance |
|---|---|---|---|---|
| SEC-PA-01 | **minor** (non-blocking) | backend-developer | `simulators/party/src/party_simulator/router.py:200-202` | The simulator data API's `_list_data` parses `offset`/`limit` with bare `int()` — a non-integer query value raises an unhandled `ValueError` that `tmf_handler` contains as a TMF 500 on the **unauthenticated public** endpoint (error-rate noise only; no data exposure, no state change, stage-throttled), and negative values slice unexpectedly (a negative limit truncates from the end). Fix: validate both as integers ≥ 0 and answer a vendor-style 400 `invalid_request` otherwise (mirroring the service's `reads.parse_paging` discipline). Board: **m-0344**. Non-blocking — fold into the next simulator touch. |

### Observations (no action)

- **`resolveReferenceByExternalId` 404-vs-403 existence oracle.** An existing
  but unassigned reference answers 403; an unknown one 404 — a PM can
  distinguish existence. This is the **designed** behavior: the contract's
  added `403` response and the TM-PA-01 fix explicitly chose "403 with no item
  data" for the full-resource lookup, while the batch `resolvePartyContext`
  deliberately avoids the leak (`notFound`, indistinguishable). Recorded, no
  action.
- **`SyncRunTrigger.scope` is a free-form string** (contract: `"all"` or a
  customer external id). Admin-only operation; the value is stored
  parameterized in the ledger and used only to filter upserts — no injection,
  no privilege effect. No action.
- **`listPartyInteraction` / sync-run reads are authentication-only** — the
  threat model's recorded accepted risk (§5); interaction content is never
  logged in full. No action.

## 3. Board record

- No open thread was addressed to security-reviewer at review start
  (`threads --open --to security-reviewer` → none).
- **m-0320** (my TM-PA-04 challenge, Flow 1 diagram): verified fixed in
  b03310f during this review — answered (m-0343) and **resolved**.
- **m-0344** (new): SEC-PA-01 red-flag posted to @backend-developer
  (minor, non-blocking).
- Developer review-requests read first: m-0339 (backend fixes e837e54 — the
  five risky spots are covered by §1's evidence: `without_none` mappers,
  counts omission, the transaction-boundary race retry, the shared fakedb,
  the filter-400-before-authorization ordering) and m-0342 (test re-run
  2f5c069 — xfail cleanup + reworded-scenario tests; the f_* suite re-run
  green here).

## 4. Test evidence re-run during this review (git f6efa6d)

| Suite | Command | Result |
|---|---|---|
| party-account unit | `uv run pytest services/party-account/tests -q` | 166 passed |
| party simulator unit | `cd simulators/party && uv run pytest tests -q` | 38 passed |
| Contract (Schemathesis) | `uv run --with schemathesis pytest tests/contract/test_party_account_contract.py -q` | 59 passed |
| Security | `uv run pytest tests/security/test_party_account_security.py -q` | 24 passed, 1 skipped (real-Cedar needs cedarpy) |
| Security (real Cedar) | `uv run --with cedarpy pytest tests/security/test_party_account_security.py -q` | 25 passed |
| Infra jest | `npx jest test/party-account-stack.test.ts test/party-simulator-stack.test.ts` | 49 passed |
| cdk-nag | `npx cdk synth Galaxy-dev-PartyAccount Galaxy-dev-PartySimulator` | clean (no nag findings) |
| Secret grep | `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` over the changed source | clean (no hard-coded secret) |
| eval/exec/JSONata grep | over `services/party-account/src`, `simulators/party/src` | clean |

```handoff
status: PASS
change: add-party-account
stage: review-security
agent: security-reviewer
summary: Security review of the add-party-account implementation (git f6efa6d): PASS. Every threat-model mitigation verified in the shipped code — TM-PA-01 per-item readPartyData gate + named-Client permit (real-Cedar verified, no blanket Client grant), TM-PA-02 PM row-filter on collections and resolvePartyContext with the no-leak notFound behavior, role gates (orderOperations/admin), principal-scoped idempotency keys + queue-path gateway dedupe (TM-PA-03), mass assignment closed by construction (read-only TMF resources + closed Pydantic/contract payloads incl. the now-closed SyncRunTrigger), fully parameterized SQL, secret hygiene (Secrets Manager only, sentinel-leak + outbox-guard tests), structurally absent SSRF (fixed base URL), admin-gated simulator control API, auth on every route, cdk-nag clean on both new stacks, dependency audits clean/justified. One minor finding (SEC-PA-01, simulator offset/limit parsing, board m-0344) — non-blocking; TM-PA-04 verified fixed (b03310f) and its thread m-0320 resolved.
artifacts:
  - openspec/changes/add-party-account/factory/review-security.md
issues:
  - id: review-security-1
    severity: minor
    owner: backend-developer
    detail: SEC-PA-01 — simulators/party/src/party_simulator/router.py:200-202 _list_data parses offset/limit with bare int(): non-integer values 500 on the unauthenticated public data API, negative values slice unexpectedly. Validate as integers >= 0 and answer a vendor-style 400. Non-blocking (board m-0344); fold into the next simulator touch.
next: factory
```

---

# Re-review addendum — Cedar policy syntax fix (017cdd3), 2026-12-08

**Scope:** the security-relevant change since the original PASS — commit `017cdd3`
(fix infra: party-account Cedar policy syntax for the Verified Permissions API,
deploy-stage). The original review is not re-litigated. Independent check of the
code-reviewer's re-review addendum (review-code.md §7.1).

## 1. Cedar policy fix — verified, no grant broadening

- **Semantic equivalence:** the type constraint moved from the invalid resource
  slot into the `when` clause (`resource is PartyCollection` / `resource is
  PartyRecord`). For a permit whose resource slot is the unrestricted `resource`
  variable, an `is`-check in the `when` clause is the standard Cedar encoding of
  the same type restriction — no grant broadening. The original resource-slot
  form was rejected by the VP API and never deployed, so there is no regression
  against live state; the fix is purely additive.
- **Bare type names are correct, not a weakening:** the identity-stack Cedar
  schema declares the entity types bare (`PartyCollection` / `PartyRecord` —
  `infra/lib/identity-stack.ts:821-822`), and py-common `authorize()` sends the
  server-side constant verbatim as the request `entityType`
  (`packages/py-common/src/galaxy_common/policy.py:275`;
  `services/party-account/src/party_account/reads.py:71-72`). A fully-qualified
  `is`-check could never match the wire convention.
- **No type-confusion bypass:** the `entityType` in the IsAuthorized request is
  set by server code per operation (fixed constants), never from request payload
  or user input; `targetCustomer` is likewise derived server-side from the item's
  customer. A caller cannot influence which `is`-check a decision is evaluated
  against.
- **Least privilege intact:** same principal class (User), same action
  (`readPartyData`), same role gate (`customerProjectManager`), same per-item
  assigned-customer gate (`context.assignedCustomers.contains(context.targetCustomer)`).
  The other four policies (recordInteraction, triggerSync, the TM-PA-01
  named-Client permit, the publish binding) are untouched by the commit.
- **Threat-model alignment:** TM-PA-01 (per-item gate + named-Client permit),
  TM-PA-02 (PM row-filter) and TM-PA-03 (queue-path idempotency) all live in
  service code, which this commit does not touch — the mitigations hold
  unchanged. Live-verified per the deploy report: assigned PM ALLOW, unassigned
  PM 403.
- **Tests:** `npx jest test/party-account-stack.test.ts` re-run here — 32/32
  pass, pinning the corrected bare-type form plus the role and context gates.

## 2. Identity seed re-run (deploy-stage) — no privilege change

The seed custom-resource handler treats any non-Delete request as a seed run and
`run_seed` is get-or-create throughout, including
`store.get_or_create_assignment(pm.sub, ASSIGNED_CUSTOMER_KEY)`
(`infra/lambda/seed/src/galaxy_seed/seed.py:189`). The re-run restores the
designed seeded state (PM → customer-a assignment, both users mirrored
`active`); it grants nothing beyond the seed's fixed, reviewed scope. No new
attack surface.

## 3. Board record

- `threads --open --to security-reviewer` → none at review start.
- No findings → no challenge/red-flag messages posted.

## 4. Verdict

**PASS.** The corrected Cedar policies match the design and threat model with no
principal/action/resource broadening; the `when`-clause constraints are sound
(server-controlled entityType, no type-confusion path); the seed re-run is
idempotent with no privilege change.

```handoff
status: PASS
change: add-party-account
stage: review-security
agent: security-reviewer
summary: Re-review of the deploy-stage Cedar syntax fix (017cdd3): PASS. The type constraint moved from the invalid resource slot into the when clause is semantically equivalent with no grant broadening; bare type names match the identity-stack schema and the py-common wire convention, and the request entityType is server-controlled (no type-confusion bypass). Role gate, assigned-customer gate and the TM-PA-01 named-Client permit are intact; TM-PA-01/02/03 mitigations unaffected (service code untouched); the Identity seed re-run is idempotent with no privilege change. Infra jest re-run 32/32.
artifacts:
  - openspec/changes/add-party-account/factory/review-security.md
issues: []
next: factory
```
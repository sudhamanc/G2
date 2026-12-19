# Security review: add-installed-base-read-and-adopt (code stage)

- **Stage:** review-security · **Reviewer:** security-reviewer · **Date:** 2026-12-19
- **Mode:** code — reviewed the delivered implementation (build @ `1c6624e2`, TEST-IB-1/2 fixes @ `f7c70512`, TEST-IB-3 contract fix @ `0e4edb50`, migration-bundle sync @ `0e2ad23a`; HEAD at review) against `factory/threat-model.md` (PASS, cycle-2 §8.4) and AGENTS.md §8.6.
- **Inputs:** proposal.md, specs/{inventory-sync,product-ordering,integration-hub,simulators}/spec.md, design.md, factory/threat-model.md, factory/test-report.md (PASS), contracts/openapi/{inventory-sync,product-ordering,integration-hub}.yaml + contracts/openapi/simulators/inventory.yaml, board m-1846 (backend build review-request), m-1882/m-1883 (test-stage review-requests), m-1845 (totals-header challenge, non-security), m-2077/m-2083 (cross-change deploy sequencing).
- **Scope note:** the change's infra tasks (7.1–7.4: Cedar action/policy seeding, adoption queue + consumer IAM, PO/simulator stack wiring, registry seeding) and the deploy (10.1/10.2) are **pending by the factory's own sequence** (decision m-2083: "finish installed-base review+docs" first). This review covers the **code** security posture. The infra legs are a devops-engineer follow-up with their own verification (queue policy, Cedar grants, `cdk-nag`, jest policy assertions — tasks 7.1/7.2 verify clauses); this review does **not** fail over the pending infra, and the code fails **closed** without it (every protected handler runs fail-closed Cedar; with no seeded policies every read/command denies 403 or 503s — never access).
- **Verdict: PASS** — no blocker, no major. One minor defense-in-depth finding recorded (SR-C-1, §4.1; non-blocking, routed to backend-developer as follow-up, board m-2212).

## 1. Verdict rationale

Every threat-model mitigation required at build time is verified **in the delivered code**, not just in tests: the installed-base read surface and the whole adoptionBatch family are fail-closed Cedar-gated (SR-TM-1's `viewAdoptionBatch` gate is implemented on all four reads); the lifecycle-intake validation gates every `modify`/`delete` item on both entries with the reference recorded in the order transaction; the hub query-parameter substitution is injection-contained and runs **before** the SSRF guard on the fully-built URL; the read-by-id path reuses the hub's encoding-protected `_resolve_path_params`; the closed `extra="forbid"` models hold on every new create surface; SQL is parameterized throughout; the callback adoption branch runs behind the delivered HMAC receiver; the simulator read surface is API-key-gated and the seed control admin-gated; secrets grep clean; dependency audits clean (`npm audit --omit=dev` → 0 vulnerabilities; `pip-audit --no-deps` over the exported no-dev dependency sets of all four changed packages → no known vulnerabilities). The three test-stage seed-control defects (TEST-IB-1/2/3) are resolved and pinned (noted, not failed — per the handoff). One new minor hardening finding (SR-C-1) — no exploitable path verified (§4.1).

## 2. Focus-area verification (delivered code)

### 2.1 adoptionBatch family + installed-base read API — authorization

**Verified.** Every new route is wrapped `tmf_handler(auth=auth_config())` (handler-side JWT, 401 keeps the TMF `Error` body) **and** authorizes before any work:

- **Installed-base reads** (`installed_base.py:list_handler_for`/`item_handler_for`): `_authorize_read()` → Cedar `readInstalledBase` on `InstalledBase`; deny → 403 + audit, VP outage → 503 `PolicyServiceUnavailable`, never access (`galaxy_common.policy.authorize` is ALLOW-only by construction — verified in `packages/py-common/src/galaxy_common/policy.py`). `customerProjectManager` is not granted (seeded-policy design, threat-model §8.1).
- **Adoption reads** (`adoption.py:_list_batches_core`/`_get_batch_core`/`_list_entries_core`/`_get_entry_core`): `_authorize_view` → Cedar `viewAdoptionBatch` — **SR-TM-1's fix is implemented** (the four reads that were "authentication only" in cycle 1 now carry the fail-closed gate; PM enumeration closed at code level).
- **Adoption commands:** create → `submitAdoptionBatch` (`accept_adoption_batch` authorizes before parsing); cancel/retry → `_authorize_manage(batch_id)` → `manageAdoptionBatch` with the batch id as resource id (User-only per design; system clients excluded).
- **Async entry** (`adoption_consumer.py`): runs **no** JWT/Cedar — the queue policy is the authorization boundary (AR-1/TM-9 pattern); `test_consumer_never_calls_cedar` pins it. The queue's IAM resource policy (scoped `sqs:SendMessage` to submitters' execution roles only) is task 7.2 — **pending infra, devops-owned** (see §3 carry-forwards).
- **Fail-closed without infra:** with the Cedar actions/policies unseeded (task 7.1 pending), every protected call denies (403) or 503s — the code never fails open. The feature is inert until 7.1/10.1 land; that is the safe direction.

### 2.2 Closed `extra="forbid"` models (no mass assignment)

**Verified.** `AdoptionBatchCreate` + `AdoptionEntryCreate` (`adoption.py:133/147`) carry `ConfigDict(extra="forbid")`; the contract's `AdoptionBatchCreate`/`AdoptionEntryCreate` carry `additionalProperties: false` (re-parsed `inventory-sync.yaml`). `InstalledBaseReferenceCreate` (`accept.py:164`) is closed `{id, inventoryType}`. The `@type` discriminator is strict (`_accept_adoption` step 1 rejects any `@type` other than `AdoptionBatch`/absent; per-entry `inventory.@type` must match `inventoryType` — `_validate_entry_content`). Unknown keys → TMF 400 naming the offender (`_adoption_validation_error`, full field path). No PATCH is added by this change. (Observation, pre-existing posture: `ItemCreate` itself does not set `extra="forbid"` and items are stored as the raw `item_payload` jsonb — the delivered TMF622 item posture, unchanged by this change; the new `installedBaseReference` field within it is closed.)

### 2.3 By-id-only `InstalledBaseClient` (no path escape)

**Verified with one minor hardening finding (SR-C-1, §4.1).** The client (`product_ordering/installed_base.py`) fetches **by id only** — the entry's `href` is never fetched (T-4), no caller-supplied URL is ever fetched (fixed `GALAXY_INVENTORY_SYNC_API_URL` stack config), redirects are not followed (`_NoRedirect` handler), the response is Pydantic-validated fail-closed (malformed → 503), and `_parse_entry` rejects an entry whose `id` differs from the requested one (503). The hub-side by-id path reuses `_resolve_path_params` (`quote(value, safe="")`) verbatim — pinned by `test_path_param_value_cannot_escape_its_segment[../../admin|x?y=1|a#b|a@b:c]`. **SR-C-1:** the client interpolates the sender-declared `entry_id` into its own URL without percent-encoding — verified **not exploitable** (stdlib `InvalidURL` blocks CRLF; the inventory-sync router's strict family/segment matching blocks `../`/`/`; `?`/`#` splits fail closed on the id-mismatch check; any normalized-path escape destination is Cedar-gated and the PO client holds `readInstalledBase` only). Fix guidance in §4.1.

### 2.4 product-ordering lifecycle-intake validation

**Verified.**

- **Conditional rule:** every item with `action: modify|delete` MUST carry an `installedBaseReference` — missing → whole-order 400 `InstalledBaseValidationFailed` naming the item, **no read needed** (`accept.py` step 5b). Unknown entry → 404 from inventory-sync → 400 naming item + entry; non-active entry → 400 naming the state. `add`/`noChange`-only orders skip the read entirely.
- **Ordering:** routing → catalog → **lifecycle (5b)** → agreement (6) → transaction — all before any write; the first failure rejects the whole order and the `Idempotency-Key` is not consumed on a 503 (retry creates exactly one order — pinned by `test_503_retry_creates_exactly_one_order`).
- **Both entries + revisions:** the step lives inside the shared `_accept` core (sync router + SQS consumer + revision `supplements` all gated identically — `test_revision_lifecycle_items_are_gated_identically`).
- **Recorded reference:** the validated reference (entry id, inventory type, source system, read timestamp) is written in the **same DSQL transaction** as the order (`repository.insert_item`, four nullable `installed_base_*` columns, parameterized) and rides the create event (`_build_resource(validated_references=...)`). `_parse_read_at` normalizes the stamp (malformed → `now`, never a crash).
- **Error hygiene (TM-20):** 400/503 bodies name the item, the entry and the reason class only — never the target's response body (`_unavailable`/`_validation_failed`; transport exceptions never echoed — `test_error_bodies_never_echo_the_target_body`).
- **R-1 residual (SR-TM-3):** unchanged from the threat model — the reference is existence + `active` only, not bound to the order's party/item product (change 12's semantic layer; m-1668 open, factory-owned). Not re-litigated here.

### 2.5 integration-hub queryParams substitution

**Verified.**

- **Injection safety:** values are URL-encoded per value (`quote(value, safe="")`) — `&`/`=`/`?`/`#` cannot inject a parameter or break out of the query string (pinned: `cust 1&x=2` → `cust%201%26x%3D2`). Names come from the registry declaration (trusted config) and are bounded at save time by `^[A-Za-z0-9._-]{1,64}$` (`registry.py:_check_query_params`) — names enter the URL raw but cannot carry `&`/`=`/`?`/`#` or move the host.
- **Falsy-zero pin:** integer `0` counts as present — `offset=0` IS appended; only missing/`null`/`""` omitted; booleans and non-scalars (dict/list) omitted; `isinstance(True, int)` sneak-in explicitly blocked. Sorted deterministic order. Pinned by `test_build_query_string_pure_semantics` + `test_filtered_collection_read_appends_every_present_field`.
- **SSRF:** substitution runs at step 4c, **before** the SSRF guard at step 6, which validates the **fully-built** URL (`target_url = base_url + substituted_path + query_string` → `ssrf.validate_url`). The query string sits after `?` and cannot alter the parsed host/port/scheme; registered-host pinning + IP-range blocking + no-redirects transport unchanged (`ssrf.py`). Pinned by `test_ssrf_guard_validates_the_fully_built_query_url` + `test_substitution_cannot_redirect_to_another_host`.
- **Save-time validation:** non-empty payload field name, name charset, queue-transport rejection — all 400 naming the operation (`test_query_params_*`). Operations without `queryParams` are untouched (backward compatible).
- **Runtime bound:** the hub deliberately keeps no invoke-side value cap; the bound lives at the caller boundary (inventory-sync `maxLength: 256` mirror, §2.6) — the accepted division recorded in threat-model §8.2.

### 2.6 SR-TM-2 carry-forwards (maxLength mirror + boundary)

**Verified.** `FILTER_MAX_LENGTH = 256` mirrored in Pydantic-free checks on every filter/query param of the read APIs (`installed_base.py:_bounded_param` + `_select` for `fields`; `adoption.py:_bounded_param` for `batchId`/`result`/`inventoryType`/`state`) — over-length → TMF 400 `InvalidInput` **at the inventory-sync boundary**, never in the hub query string. Contract `maxLength: 256` re-parsed on the eight filter params (`CustomerIdFilter`, `SiteIdFilter`, `SpecificationIdFilter`, `InstalledBaseStateFilter`, the three `*Fields`, `AdoptionBatchIdFilter`); enum-valued params bounded by their closed schemas. `fields=` allow-lists validated **before** any hub call (unknown attribute → 400). Paging bounded (`limit` 1–1000, `offset` ≥ 0).

### 2.7 Simulator seed control (`/_sim/inventory/seed`) + read surface

**Verified.**

- **Admin gating:** `_seed_core` calls `_require_admin()` — handler-side `"admin" in caller.roles` on the **verified** `cognito:groups` claim, fail closed (no Cedar call); missing/non-admin token → 401/403 (contract-pinned: `test_inventory_simulator__seed__missing_token_is_tmf_401`, `…non_admin_is_tmf_403`). The scenario control (`/_sim/inventory/scenario`) is admin-gated the same way.
- **Read routes:** every new GET route calls `_require_api_key(request)` (the delivered API-key secret; no new secret) — pinned by `test_read_requires_api_key_on_every_new_route`.
- **Filter hygiene (TM-17):** filter values are **matched in code** (`store.read_items` scan) — they never enter DynamoDB key/index construction. Reads are side-effect-free and idempotent (pinned: `test_repeated_reads_change_nothing`).
- **Seed bounds:** `_SEED_MAX_ENTRIES = 500`; seedable-key allow-lists (`_SEED_MUTABLE_KEYS`/`_SEED_ENTRY_KEYS`) reject unknown fields; deterministic ids from `(seed, inventoryType, customerId, siteId, position)`; merge-by-id; reset clears seeded state.
- **TEST-IB-1/2/3 (noted, not failed — per the handoff):** all three resolved — TEST-IB-1 (out-of-range/list-nested float → 400, `_reject_unstorable_numbers` recursive) + TEST-IB-2 (`heldIds` in the seed response, `store.held_item_ids()`) @ `f7c70512`; TEST-IB-3 (contract `minLength: 1` on `siteId` → `siteId: ""` schema-invalid → 400) @ `0e4edb50`. Strict-xfail markers lifted; pins assert the fixed behavior. The seed operation stays excluded from the generated conformance suite (harness isolation) — a test-harness measure, not a security gap.

### 2.8 Callback adoption branch (spoofing)

**Verified.** The adoption branch runs **inside** `_callback_core` **after** `verify_callback_signature` (HMAC over `"<timestamp>.<raw body>"`, `hmac.compare_digest` constant-time, 5-minute replay window — delivered receiver, no new secret/path). The adoption lookup requires `external_ref` + entry state `dispatched` (`load_adoption_entry_by_external_ref`: `WHERE external_ref = %s AND state = 'dispatched'`); `inventory_update` is looked up first, then `adoption_entry`. A confirmation landing on a cancelled batch takes the divergence record (log + metric + fallout — never applied, never dropped); confirmation-id idempotency makes redeliveries no-ops. Callback body validated (`externalRef`/`confirmationId`/`result.status` shape) before any state change.

### 2.9 Events, secrets, SQL, dependencies

- **Events (TM-15/TM-16):** the adoption family is batch-scoped (`order_id=None` — no `orderid` extension; the publish boundary requires it only for event names containing `Order`, none of the five does); subject = batch/entry id; bodies carry the rollup subset + entry references + TMF fields only — never the target's body, never a secret; outbox rows commit in the same DSQL transaction as the state change (exactly one event per committed transition); boundary rule 6 secret guard unchanged.
- **Secrets:** targeted grep over the four changed packages — **clean** (no AWS access-key pattern outside py-common tests/README's documented AWS example keys; no hardcoded secret/password/token literal; all `secret`/`token` matches are secret-ARN references, function parameters or M2M token plumbing). No new Secrets Manager secret. **No durable executions** in this change (D9) — there are no step results to leak into. The consumer's env-drop of the callback-secret vars is task 7.2 (pending infra). Model API keys untouched; never returned by any API.
- **SQL (§8.4):** parameterized only — every value is a `%s` placeholder; the f-strings in `repository.py` interpolate **static column-list constants** (`_BATCH_COLUMNS`/`_ENTRY_COLUMNS`), never caller input; guarded transitions are `UPDATE … WHERE id = %s AND state = %s`; `UNIQUE(idempotency_key)` + stable per-entry keys `<batchId>#e<index>`; one DDL statement per migration; `CREATE INDEX ASYNC`; typed columns for every filter/sort field (`payload` the sole opaque jsonb).
- **Dependencies:** `npm audit --omit=dev` → **0 vulnerabilities**; `uvx pip-audit --no-deps` over the exported no-dev dependency sets of inventory-sync, product-ordering, integration-hub and the inventory simulator → **no known vulnerabilities** (the workspace `uv.lock` is not directly pip-audit-readable; per-package `uv export` + `--no-deps` used).
- **Frontend / agents:** no UI or agent changes (MCP exposure is contract-driven; no new tool definitions). Cedar is default-deny per client — no agent client gains access from this change; side-effecting adoption tools must enter the agent confirmation set when change 12 grants access (carried forward, threat-model §4).

## 3. Threat-model mitigations verified

| Carry-forward (threat-model §7/§8.4) | Verified in code? |
|---|---|
| New queue's IAM resource policy admits only submitters' roles (TM-9) | **Pending infra** — task 7.2 (devops); consumer runs no Cedar/JWT (code-side pin `test_consumer_never_calls_cedar`); queue policy is the boundary by design |
| `additionalProperties: false` + `extra="forbid"` on the closed create schemas (TM-18) | **Yes** — §2.2 |
| Read-by-id operations reuse `_resolve_path_params` verbatim (TM-13) | **Yes** — §2.3 (+ the new PO-direct-edge hardening SR-C-1) |
| `offset=0` appended, absent fields omitted (SR-TM-2 falsy-zero) | **Yes** — §2.5 |
| Pydantic `maxLength: 256` mirror on the read handlers (SR-TM-2) | **Yes** — §2.6 |
| `apiKeyAuth` on every new simulator read route; admin gate on `/_sim/inventory/seed` (TM-17) | **Yes** — §2.7 |
| Cedar build-stage suite: PM denied 403 on `viewAdoptionBatch`; PO client denied on it + accepted on `readInstalledBase`; role-set consistency (§8.4 cases 1/3/4) | **Code-side gate implemented** (§2.1); the live Cedar seeding + the four pinned cases are task 7.1 (devops) + the 10.1 deploy — deploy-gated per the test-report; case 2 (VP outage fail-closed) covered at build level (`authorize` is ALLOW-only by construction) |
| Audience wiring (PO M2M client in inventory-sync's `GALAXY_AUTH_AUDIENCE`) | **Pending infra** — task 7.1 (m-1252 pattern); verified live by §8.4 case 3 once deployed |
| `cdk-nag` clean | **Pending infra** — tasks 7.1–7.4/10.1 verify clauses (devops); the change touches no infra code yet (git status clean for `infra/`) |

## 4. Findings

### 4.1 SR-C-1 — `InstalledBaseClient` interpolates the sender-declared entry id into the read URL without percent-encoding

- **Severity:** minor (defense-in-depth hardening; **no exploitable path verified**) · **Owner:** backend-developer · **Board:** red-flag m-2212 → `@backend-developer`
- **Where:** `services/product-ordering/src/product_ordering/installed_base.py:260-263` (`read_by_id` builds `f"{base}{BASE_PATH}/installedBase/{inventory_type}Inventory/{entry_id}"`); `contracts/openapi/product-ordering.yaml:3132` (`InstalledBaseReferenceCreate.id` — `minLength: 1`, no pattern/maxLength).
- **Explanation:** the entry id is sender-declared (TMF622 `installedBaseReference.id`, trusted first-party M2M) and is interpolated raw into the outbound URL — unlike the hub's own path substitution (`quote(value, safe="")`, ADR-0018/TM-13). **Verified not exploitable today:** (1) CRLF — `urllib` raises `InvalidURL` ("URL can't contain control characters"), so request smuggling is blocked by the stdlib (tested empirically); (2) `../` and `/` — the inventory-sync router matches the family by the **first** segment and the `installedBase` branch requires `len(rest) <= 2`, so extra/dot segments 404; even if a gateway normalized the path, the escaped destination families are Cedar-gated and the PO client is granted `readInstalledBase` only (`viewAdoptionBatch` denial is a pinned §8.4 case); (3) `?`/`#` — `urlsplit` splits them into query/fragment, the by-id handler ignores extra query params, and `_parse_entry`'s `entry.id != entry_id` check fails closed (503); (4) percent-encoded ids (`%2F`) are not path separators at the router and are double-encoded by the hub's `_resolve_path_params`. No confidentiality/integrity/availability breach is reachable; the design does not specify encoding on this edge (it specifies by-id-only, no-redirects, fixed URL, Pydantic fail-closed — all implemented).
- **Fix guidance (either, cheap):** (a) percent-encode the entry id before interpolation — `quote(entry_id, safe="")` — mirroring the hub's `_resolve_path_params` posture (the substituted segment is then exactly the encoded value; no raw `/ ? # @ :` survives); and/or (b) bound the contract — add a pattern (e.g. `^[A-Za-z0-9._:-]{1,128}$`) + `maxLength` to `InstalledBaseReferenceCreate.id` so a malformed id is a 400 at the intake boundary. Add a unit pin (a crafted id like `../../admin` / `x?y=1` yields an encoded segment / a 400, never a different resource).
- **Disposition:** non-blocking — verdict stays PASS (minor-only). Routed to backend-developer as follow-up hardening; the factory may fold it into a future change or dispatch it as a small fix.

### 4.2 Noted, not failed (per the handoff)

- **TEST-IB-1/2/3** (simulator seed control): resolved @ `f7c70512` + `0e4edb50`, strict-xfail markers lifted, pins assert the fixed behavior (§2.7). Non-blocking; recorded for the trace.
- **m-1845** (totals-header challenge → technical-designer): the hub seam's `InvokeResult` carries no target headers, so installed-base collection totals are derived (exact-when-short / lower-bound-when-full). Not a security defect (no host escape, no data leak — the derived total is a count, never another customer's data); the design sign-off is technical-designer's. Noted.
- **SR-TM-3 / SR-TM-4** (threat-model minors, factory-owned): unchanged — R-1 reference-binding residual → change 12 (m-1668); pre-existing auth-only `GET /inventoryProjection` exposure (m-1667). Not re-litigated.

## 5. Verdict

> **PASS** — no blocker, no major. One minor defense-in-depth finding (SR-C-1, §4.1, owner backend-developer, board m-2212) recorded as non-blocking follow-up. Every threat-model build-time mitigation is verified in the delivered code (§2, §3); the pending infra legs (Cedar seeding, queue IAM, audience wiring, `cdk-nag`) are devops-owned tasks 7.1–7.4/10.1–10.2 with their own verify clauses, and the code fails closed without them. Dependency audits clean; secrets grep clean; SQL parameterized; all new surfaces authenticated + authorized + input-validated.

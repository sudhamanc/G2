# Security review: add-inventory-sync (mode: `code`)

Reviewer: security-reviewer. Inputs: the handoff's files-changed list
(`services/inventory-sync/src/inventory_sync/`, `simulators/inventory/`,
`infra/lib/inventory-sync-stack.ts`, `infra/lib/inventory-simulator-stack.ts`),
`openspec/changes/add-inventory-sync/{design.md,specs/,factory/threat-model.md}`,
`contracts/openapi/inventory-sync.yaml`,
`contracts/openapi/simulators/inventory.yaml`, AGENTS.md §8.6, the delivered
hub contract on `change/add-integration-hub` (for the seam auth check), and
`factory/test-report.md` (audits). Branch `change/add-inventory-sync`, HEAD
`48369f1`. Code was read in full; the synthesized CloudFormation templates in
`infra/cdk.out/` were inspected directly (fresh `npx cdk synth` of both stacks
succeeded — cdk-nag `AwsSolutionsChecks` clean, all suppressions carry written
reasons).

**The known hub-seam deploy-time dependency (m-0345, resolved by the architect
in m-0347 — seam flips `stub`→`http` at deploy) is NOT re-litigated here.**
Finding SEC-IS-01 below is a separate, code-level defect in the adapter's auth
wiring that must land before that flip.

## Verdict

**PASS** (review cycle 2 — see the Re-verification section at the end of this
document). Cycle 1 returned **CHANGES_REQUESTED** with one major finding
(SEC-IS-01, owner `backend-developer`); it was fixed in commit `8330996` and
re-verified green at HEAD `52c4ac5`. Every threat-model mitigation verified in
the shipped code now holds, including the hub-seam auth wiring. No blocker; no
minor findings; the recorded residuals (AR-1…AR-7, the simulator PATCH posture,
the DNS-TOCTOU residual) are accepted as recorded in the threat model.

## Findings

| Id | Severity | Owner | File:line | Detail |
|---|---|---|---|---|
| SEC-IS-01 | **major** | `backend-developer` | `services/inventory-sync/src/inventory_sync/deps.py:113`, `hub_adapter.py:114-123` | **The hub seam is wired without the M2M bearer.** `deps.get_hub_seam()` constructs `HttpHubSeam(base_url=GALAXY_HUB_URL)` with no `token_provider`, so `_post` sends no `Authorization` header (the header is added only when a provider exists). The delivered hub (change/add-integration-hub: `contracts/openapi/integration-hub.yaml` description + `router.py` route table) requires **"M2M bearer + `hub_caller` gate"** on `POST /invoke` and `POST /poll` — an unauthenticated call is rejected. The design's trust-boundary table ("inventory-sync's own M2M identity for the hub") and `HttpHubSeam`'s own docstring ("with the M2M bearer") both mandate it. Impact at the seam flip: every dispatch/poll 401/403s, `HttpHubSeam._post` maps the HTTPError to a *retryable* failure, instructions exhaust the retry policy and fail into fallout — the core lifecycle cannot complete against the real hub. The token provider already exists and is wired for the publish path (`deps.get_publisher()` → `m2m.m2m_token_provider()`); the seam simply omits it. **Fix (one line + a test):** `HttpHubSeam(base_url=..., token_provider=m2m.m2m_token_provider())` in `get_hub_seam()`; add a `test_hub_adapter.py` leg asserting the `Authorization: Bearer <token>` header is sent when the seam is `http`. Board: m-0348. |

No other findings. The checks below all passed.

## Threat-model mitigations verified in the shipped code

| Mitigation | Verified? | Evidence |
|---|---|---|
| **TM-IS-01 — callback secret + grant split** | **Yes** | `callback.py:65` uses the RECEIVER secret `galaxy/dev/inventory-sync/callback-hmac`; the simulator signs with the REGISTRY entry's secret `galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac` (`simulators/inventory/src/inventory_simulator/callback.py:52-54`). Synthesized IAM (inspected in `cdk.out/`): InventorySync **API** role reads `callback-hmac*` + `m2m-client-secret*`; **consumer** and **sweeper** roles read `m2m-client-secret*` only; **simulator** role reads `inventory-simulator/api-key*` + `integration-hub/registry/inventory-simulator/callback-hmac*` — **never** the receiver secret. Env split confirmed in the templates: `GALAXY_CALLBACK_HMAC_SECRET_ARN` is set on the API function only; the simulator env carries only `SIM_API_KEY_SECRET_ARN` + `SIM_CALLBACK_HMAC_SECRET_ARN` (registry). Jest assertions in `infra/test/inventory-{sync,simulator}-stack.test.ts` pin the same. |
| **TM-IS-04 — consumer/sweeper over-grant dropped** | **Yes** | Same evidence as above: consumer/sweeper env drops `GALAXY_CALLBACK_HMAC_SECRET_ARN` (stack lines 447-452, 514-516; templates confirm `False` for all three non-API functions), grants scoped to the m2m path only. |
| **HMAC callback receiver (T-9)** | **Yes** | `callback.py:106-137`: HMAC-SHA256 over `"<X-Galaxy-Timestamp>.<raw body>"` — `request.raw_body` is the true raw body (`py-common/handler.py:105-108`, base64-decoded, never re-serialized); ±300 s replay window (future-dated timestamps rejected too); `hmac.compare_digest`; missing/malformed/mismatched/expired → 401 `InvalidSignature` before any state change; unknown `externalRef` → 404 logged (the log carries `external_ref_present: True`, never the value); redelivery → no-op 200 via the guarded transition (`apply_confirmation` re-reads: already `confirmed` → no-op). The route is `exempt=True` on the factory — verified the factory *requires* an explicit exempt flag and that the HMAC check runs inside the core before any work. Contract declares the `hmacSignature` scheme on the receiver. |
| **TM-IS-05 (tm-5) — constant-time API-key compare** | **Yes** | `simulators/inventory/src/inventory_simulator/router.py:110-122`: `hmac.compare_digest(expected, supplied)`; empty/missing key rejected before the compare; wrong key → TMF 401, no state change. Security test (h) in `tests/security/test_inventory_simulator_security.py` asserts the same per the test report. |
| **TM-IS-03 — `url_guard` (SSRF on the admin-configurable `callbackUrl`)** | **Yes** | `url_guard.py`: https-only; IP literals rejected in blocked ranges; **every** resolved address checked (`is_private`/`is_loopback`/`is_link_local`/`is_unspecified`/`is_multicast` — Python's `is_private` follows the IANA special-purpose registry, so it covers the design's list and more: 10/8, 172.16/12, 192.168/16, 127/8, 169.254/16 incl. 169.254.169.254, fc00::/7, ::1, fe80::/10); resolution failure and malformed resolver answers **fail closed**; `urlsplit().hostname` is userinfo-safe (`https://good@evil/` resolves/validates `evil`). Re-checked at config-write (`router.py:399-405`, previous config kept on 400) **and** at every send (`callback.py:110-119`, abort + log). Redirects not followed (`_NoRedirect` handler). The DNS-TOCTOU residual is bounded by the admin-only surface — recorded in the threat model, accepted. |
| **Admin control API authz (T-20)** | **Yes** | Every `/_sim/inventory/*` core calls `_require_admin()` — `"admin" in caller.roles` on the **verified** `cognito:groups` claim, fail closed; the control routes are the only ones wrapped with `auth=auth_config()` (JWT); audience is the PKCE web client only (M2M clients cannot reach the control API — stack props + `GALAXY_AUTH_AUDIENCE`). The API key value is never returned (only `apiKeyConfigured: true`, `router.py:228-234`). Invalid config keys → 400 with the previous config kept. |
| **Secrets handling (T-10/T-26)** | **Yes** | All three secrets (M2M client secret, receiver callback secret, simulator API key + registry callback secret) are Secrets-Manager-only, read at run time; no secret value in any env var (templates confirm), no stack output carries one (outputs: `ApiEndpoint`, queue URL/ARN, role ARNs). `m2m.py` caches the **token** (55 min), never the secret; the token-exchange error path names only the exception type (never echoes the request body that carries the secret). `ConnectorResult.data` is never logged in full; `publish_rows` logs only `eventId`/`status`/`error_type`. `assert_no_secrets` runs in `OutboxWriter` before every outbox row (py-common, delivered) and is re-checked at the hub boundary. Repo scan: `git grep -nE "(api[_-]?key\|secret\|password\|token)\s*[:=]\s*['\"][A-Za-z0-9+/=_-]{12,}"` over the changed dirs → only test sentinels (`SENTINEL-secret`, `wrong-secret`, `registry-secret`). No `eval`/`exec`/`subprocess`/`pickle`/`yaml.load` anywhere in the changed source. |
| **Injection (T-7)** | **Yes** | `repository.py`: every statement is a fixed literal with `%s` placeholders; filter conditions are fixed literals selected from `_UPDATE_CONDITIONS`/`_PROJECTION_CONDITIONS`/`_FALLOUT_CONDITIONS` dicts (values are parameters); `LIMIT/OFFSET` are parameters; `fields=` is a post-query allow-list projection (`updates.py:159-181`, unknown attribute → 400, required fields always kept) and never reaches SQL text; `{id}` path values are UUID-validated before use (`updates.py:296-299`); the jsonb `payload` is never filtered on. Guarded transitions are atomic `UPDATE … WHERE id = %s AND state = %s` with the expected state as a bound parameter. No f-string/concatenated SQL with values (the `+ where` concatenations join fixed literals only). |
| **Mass assignment (T-5/T-6)** | **Yes** | `InventoryUpdateCreate` is `extra="forbid"` closed (state/id/href/attempts → 400 naming the key); the inventory member is validated against the closed per-type models with the `@type` discriminator match; the assignment `PUT` body is closed `{systemId}` only and names a registry entry **id**, never a URL. No PATCH is exposed on the inventory resources. |
| **Hub seam auth** | **Yes (cycle 2 — fixed in 8330996, verified in the Re-verification section below)** | The fix: `deps.get_hub_seam()` wires `token_provider=m2m.m2m_token_provider()`; `_post` sends `Authorization: Bearer <token>` on both `/invoke` and `/poll`. (The "no caller-supplied URL is fetched" half of T-8 holds: the only outbound targets are the fixed `GALAXY_HUB_URL`/`GALAXY_HUB_PUBLISH_URL` stack config, the fixed Cognito token endpoint, JWKS/VP/Secrets endpoints; the assignment names a registry entry id.) |
| **Async entry authorization (T-18/AR-1)** | **Yes (as accepted)** | The queue policy grants `sqs:SendMessage` to the dedicated submitter role only (`grantSendMessages`, never a wildcard); the submitter role is created by this stack with account-root trust (documented AR-1); SSL-only enforcement on the intake queue; the consumer runs no JWT/Cedar step exactly as the accepted-risk record states. |
| **Fail-closed authz (T-11)** | **Yes** | `authorize()` (py-common, delivered) is called before any work on create/cancel/retry/assignment-replace; `GALAXY_POLICY_FORCE_FAIL` is never set in any stack (confirmed in both stacks' comments and templates). |
| **Cedar policies (T-2/T-3)** | **Yes** | `name/inventorySubmitUpdate` (order-operations role OR the pinned submitter client id — deploy-time interpolation, never a literal), `name/inventoryManageAssignment` (**User only**; system clients excluded), `name/inventorySyncPublishBinding` (pins the publisher client to `sourceComponent == "inventory-sync"`). Additive `CfnPolicy`s in the existing store. Real-Cedar deploy-smoke legs are the recorded verification item (T-29/m-0015 lesson). |
| **DLQ replay safety** | **Yes** | The async entry **requires** the `Idempotency-Key` message attribute (absent → permanent 400-class, logged + acked — `consumer.py:121-127`); `UNIQUE(idempotency_key)` resolves every redelivery to the original; the simulator's `IDEM#` record is written before the callback-mode sleep; confirmations are idempotent on the confirmation identifier; the outbox `published_at` marking is conditional. |
| **Correlation-id handling (T-23)** | **Yes** | `resolve_correlation_id` substitutes (never echoes) on mismatch; the routers never log the raw header; the consumer resolves the attribute through the same helper. |
| **Least-privilege IAM / cdk-nag** | **Yes** | Fresh `npx cdk synth Galaxy-dev-InventorySync Galaxy-dev-InventorySimulator` succeeded — cdk-nag `AwsSolutionsChecks` clean; every suppression (APIG4 handler-side auth, SQS4 internal DLQ, SMG4 static placeholder secrets, IAM4/IAM5 scoped wildcards, L1 Python 3.13, the Scheduler `:<name>:*` target) carries a written reason matching the delivered precedents. Per-function grants match design §10 exactly (verified against the synthesized templates, above). |
| **Dependency audits** | **Yes (recorded)** | Test report §"Dependency audits": `pip-audit` clean across the uv workspace; `npm audit` → 22 findings (3 high) **all in dev tooling** (`@fission-ai/openspec` pinned 2.3.0 → tar advisories; jest chain; aws-cdk-lib via minimatch), all pre-existing, none in shipped runtime code, with the recorded justification (the only offered fix downgrades the pinned OpenSpec CLI). No shipped-code vulnerability; no action from this review. |
| **Frontend / agents / prompt injection** | **N/A** | No UI, no agents/MCP tools in this change (proposal scope). The contract's future tool surface carries the forward obligation (T-24) — recorded in the threat model. |

## Recorded residuals (no action — accepted in the threat model)

- **AR-1** the async queue is the authorization boundary (queue policy = control); forward obligation when change 6 wires the submitter.
- **AR-2** reads are auth-only (no customer-scoping dimension yet; changes 19–23).
- **AR-3…AR-7** DSQL `admin` role, cross-submitter idempotency collision, token-revocation window, no audit of successful mutations, sweeper latency.
- The simulator's merge-patch `PATCH /{id}` is API-key-protected, ephemeral, simulator-owned state; the platform's update path uses POST — recorded, no action.
- The DNS-rebinding window on the simulator's `callbackUrl` is bounded by the admin-only surface (TM-CPQ-01 precedent).
- The registry-namespace callback secret is created by the simulator stack until change 7's hub takes ownership — **forward obligation: change 7 must adopt, not duplicate, it** (recorded in the stack comment and the threat model).

## Board

- m-0348 (challenge, `@backend-developer`): SEC-IS-01 — posted; must be answered
  and resolved (fix verified in-thread) before this stage's CHANGES_REQUESTED
  converts to PASS.
- No open threads were addressed to security-reviewer at review start.
- The hub-seam deploy dependency (m-0345/m-0347) is acknowledged as resolved at
  design level and is not re-litigated; SEC-IS-01 is the code-level item that
  must land before the flip.

---

## Re-verification (review cycle 2 — SEC-IS-01)

Reviewer: security-reviewer. Re-review of the review-cycle-1 fix batch on branch
`change/add-inventory-sync`, HEAD `52c4ac5` (fix commit `8330996`, test-helper
fix `46e0412`). No code was edited by this review.

### SEC-IS-01 — verified FIXED

1. **Seam wiring (the fix itself).** `deps.get_hub_seam()` (services/inventory-sync/src/inventory_sync/deps.py:104-126) now builds
   `HttpHubSeam(base_url=os.environ.get("GALAXY_HUB_URL", ""), token_provider=m2m.m2m_token_provider())`
   in `http` mode — the same dedicated provider the publish path uses. Commit `8330996`
   ("fix(inventory-sync): wire the M2M bearer into the hub seam"), confirmed an ancestor of HEAD.
2. **Header path.** `HttpHubSeam._post` (hub_adapter.py:163-168) adds
   `Authorization: Bearer <token_provider()>` whenever a provider is wired; both `invoke`
   (line 210) and `poll_status` (line 241) route through `_post`, so the bearer is sent on
   **both** hub routes the delivered hub gates (`/invoke`, `/poll`).
3. **Header-assertion tests (all pass).** `tests/test_hub_adapter.py`:
   - `test_http_seam_sends_m2m_bearer_on_invoke_and_poll` (line 331) — asserts
     `Authorization == "Bearer tok-123"` on the captured invoke AND poll requests;
   - `test_http_seam_without_token_provider_sends_no_bearer` (line 358) — negative leg
     (no header without a provider);
   - `test_deps_get_hub_seam_wires_m2m_token_provider` (line 458) — end-to-end through
     `deps.get_hub_seam()` with `m2m._get_token` stubbed and `urlopen` captured, asserting
     `Bearer tok-deps` on the outgoing invoke.
4. **Token hygiene (re-checked with the fix).** `m2m._get_token()` reads the client secret
   from Secrets Manager at run time, caches the token with a TTL, and its error path names
   only the exception type (never echoes the request that carries the secret). No token or
   secret appears in `hub_adapter.py` logging or in any step result.
5. **Test-helper defect m-0363 — verified FIXED.** `tests/security/test_inventory_simulator_security.py`
   now flattens CDK intrinsics via `_flatten_intrinsic` (line 116: `Fn::Join` literal parts
   concatenated, `Fn::Sub` template string, single-dict Resource wrapped) before the
   substring assertions. `pytest tests/security/test_inventory_simulator_security.py -k "tm_is_01 or tm_is_04"`
   → **3 passed** — TM-IS-01/TM-IS-04 read the real secret ARNs and pass: the simulator role
   reads only api-key + the registry callback secret (never the receiver secret); of the
   inventory-sync functions only the API role reads the receiver secret; consumer/sweeper
   hold m2m only.

### Suite results (re-run at HEAD 52c4ac5)

| Suite | Result |
|---|---|
| `tests/security` | **160 passed, 2 skipped** (cloud-skipped) — green |
| `services/inventory-sync/tests` | **225 passed** — green |
| `simulators/inventory/tests` | **86 passed** — green |

### Verdict (cycle 2)

**PASS.** SEC-IS-01 is genuinely fixed in the shipped code: the seam carries the M2M
bearer on both gated hub routes, the header-assertion tests pin it, and the security
suite (including the previously-crashing TM-IS-01/TM-IS-04 legs) is green. No new
findings in the fix batch. The mitigation-table row "Hub seam auth" above is updated
to Yes. Board: m-0348 answered in-thread with this verdict; m-0363's fix verified.

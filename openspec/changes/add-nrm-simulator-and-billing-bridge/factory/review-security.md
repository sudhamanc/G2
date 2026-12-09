# Security code review: add-nrm-simulator-and-billing-bridge

Mode: `code` (post-build, fast-track — full threat model + security review
deferred from pre-build). Reviewed against `factory/threat-model.md` (full
STRIDE, T-1…T-20) and AGENTS.md §8.6.

**Files reviewed:** `services/billing-bridge/src/billing_bridge/` (router,
accept, instructions, callback, repository, hub_adapter, m2m, events,
consumer, sweeper, config, domain, deps, projection, fallout),
`simulators/nrm/src/nrm_simulator/` (router, apply, callback, url_guard,
store, config, seed, domain, deps), `infra/lib/billing-bridge-stack.ts`,
`infra/lib/nrm-simulator-stack.ts`, the contracts
(`contracts/openapi/billing-bridge.yaml`, `contracts/openapi/simulators/nrm.yaml`,
`contracts/asyncapi/billing-bridge.yaml`), and the stack tests
(`infra/test/billing-bridge-stack.test.ts`, `infra/test/nrm-simulator-stack.test.ts`).

## Verdict

**PASS** — no blocker or major findings. Two **minor** findings (SEC-01,
SEC-02), both owned by `backend-developer`, both advisory (fix at the owner's
discretion or in a follow-up change; neither blocks archive).

Verification runs performed for this review:

- `uv run pytest` in `services/billing-bridge` — **178 passed**; in
  `simulators/nrm` — **64 passed** (242 total, green as handed off).
- `npm audit --omit=dev` — **0 vulnerabilities**.
- `uvx pip-audit` over the exported workspace dependency set — **no known
  vulnerabilities**.
- `npx cdk synth Galaxy-dev-BillingBridge Galaxy-dev-NrmSimulator` — succeeds
  with the `cdk-nag` `AwsSolutionsChecks` plugin active; **0 nag violations**
  in either template's metadata (the documented `Validations.of`
  acknowledgments — APIG4 handler-side auth, SQS4 internal DLQ, SMG4 static
  placeholder, L1 Python 3.13, IAM4 basic execution role, IAM5 secret-path
  trailing wildcards — all carry written reasons and match delivered
  precedents).
- Secrets grep `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"`
  over `services/billing-bridge` + `simulators/nrm` + both stacks — **clean**
  (every hit is a secret *name/ARN/env-var reference* or a test fixture; no
  secret value, no hard-coded credential).
- No `eval`/`exec` anywhere in either package; every SQL statement is a fixed
  literal with `%s` placeholders (the f-string SQL in `repository.py`
  interpolates only module-level column-list constants — no request data ever
  reaches statement text; `fields=` is a post-query projection).

## Findings

### SEC-01 — minor — unencoded path segment in the catalog read (path injection)

- **File:** `services/billing-bridge/src/billing_bridge/hub_adapter.py:491`
  (`CatalogClient.get_product_specification`)
- **Explanation:** the submitter-supplied `productSpecification.id` (contract:
  `type: string, minLength: 1` — no format constraint) is interpolated into the
  catalog URL path: `f"{base}/tmf-api/productCatalogManagement/v5/productSpecification/{spec_id}"`.
  A value containing `/`, `..`, `?` or `#` steers the M2M-authenticated GET to
  a different path on the **same** product-catalog host (e.g.
  `../../<other-endpoint>`). Impact is bounded: the host is fixed stack config
  (no SSRF to an arbitrary host, no bearer leak to another host), the caller is
  a Cedar-gated trusted system principal, and the target is a read API the
  bridge's M2M client can already read. It is nonetheless an unvalidated
  request-shaping surface and a deviation from the "validate all input at every
  boundary" standard.
- **Fix guidance:** validate the id before use (UUID or a conservative charset
  regex — catalog ids are UUIDs in the delivered product-catalog), or encode it
  with `urllib.parse.quote(spec_id, safe="")`. A one-line change in
  `CatalogClient.get_product_specification` (and a unit test for the
  traversal-shaped id).
- **Owner:** `backend-developer`. **Threat row:** T-13 (input validation).

### SEC-02 — minor — callback correlation by external ref is not scoped by state/kind

- **File:** `services/billing-bridge/src/billing_bridge/repository.py:422`
  (`load_instruction_by_external_ref`), used by
  `callback.py:_callback_core` (line ~362)
- **Explanation:** the receiver correlates a confirmation by
  `external_charge_ref` and returns the **first** matching row with no
  ordering and no state/kind filter. A charge-stop instruction carries the same
  `external_charge_ref` as the confirmed charge-start it stops, so a callback
  carrying that ref could correlate to the already-`confirmed` charge-start row
  instead of the in-flight charge-stop — the guarded transition would then
  report a conflict (409) and the real confirmation would wait for the
  sweeper's poll. In practice this is theoretical today: the simulator sends
  callbacks only for charge-starts, `stopCharge` completes synchronously (no
  callback leg), and the sweeper polls per-instruction with the row in hand.
  Recorded for hardening, not a live defect.
- **Fix guidance:** scope the lookup to the correlatable states —
  `WHERE external_charge_ref = %s AND state = 'sent'` (or add
  `ORDER BY updated_at DESC LIMIT 1` plus a kind filter at the call site) —
  with a unit test for the shared-ref case.
- **Owner:** `backend-developer`. **Threat row:** T-4/T-6 (confirmation
  integrity).

## Threat-model mitigations verified

| Threat | Mitigation verified in the build | Verdict |
|---|---|---|
| T-1 unauthorized charge start/stop | Handler-side JWT (`tmf_handler(auth=auth_config())`, audience = PKCE + submitter client) on every route; fail-closed Cedar `submitBillingInstruction` / `manageBillingInstruction` (`accept.py:540`, `instructions.py:332/394`); reads auth-only; VP deny → 403, VP down → 503 (delivered `authorize`) | **Yes** |
| T-1/T-9 retry user-principal gate | `_require_operator()` (`instructions.py:375`) — `caller.kind == "user"` + `order-operations` in `cognito:groups`, else 403; a machine never retries | **Yes** |
| T-2 double-charge — three idempotency layers | (a) DSQL `UNIQUE(idempotency_key)` (`migrations`, `repository.insert_instruction`; `UniqueViolation` → load original, return original 201 — `accept.py:458`); (b) `IdempotencyGateway` principal-scoped fast path on the sync entry (`create_handler`, `IdempotencySpec(required=True)`); (c) simulator `IDEM#` records + `CHARGEIDX#orderitem#` duplicate-start guard (`apply.py:120,202`). **Every dispatch/re-dispatch carries the instruction's own key — `dispatch_instruction` reads `instruction["idempotency_key"]`, no new key is ever generated** (accept inline, operator retry `instructions.py:444`, sweeper `sweeper.py:101/115`) | **Yes** |
| T-2/T-5 redelivered confirmation | Guarded `UPDATE … WHERE id=%s AND state='sent'`; `rows_affected=0` → re-read: already `confirmed` → no-op 200, no second projection change, no second event (`callback.apply_confirmation:228`) | **Yes** |
| T-3 PONR-at-dispatch | `cancel_accepted` is a guarded `accepted → cancelled` only (`repository.py:550`); `sent`/`confirmed`/`failed` → 409 `PastPointOfNoReturn` (`domain.cancel_outcome`), instruction unchanged, no call to the billing system; post-confirmation cancellation is a new charge-stop instruction; charge-stop requires `active` state + recorded ref, supplied-ref disagreement → 409 (`accept._resolve_charge_stop`); charge-stop failure keeps the charge `active` (`domain.failure_billing_state`) | **Yes** |
| T-4 callback spoofing | HMAC-SHA256 over `"<timestamp>.<body>"` (`callback.verify_callback_signature`), receiver secret from Secrets Manager at run time, `hmac.compare_digest` (constant-time), missing/malformed/mismatched → 401 `InvalidSignature`, unknown external ref → 404 + log; closed payload validation (`externalRef`/`confirmationId`/`result.status` required) | **Yes** |
| T-5 replay window | ±300 s (`CONFIRMATION_REPLAY_WINDOW_S = 300`), future-dated signatures rejected; timestamp is part of the signed input | **Yes** |
| TM-IS-01/04 split-secret topology as built | Receiver secret `galaxy/dev/billing-bridge/callback-hmac` created by the BillingBridge stack, `GALAXY_CALLBACK_HMAC_SECRET_ARN` + `GetSecretValue` scope on the **API function role only**; consumer + sweeper env and grants drop it (stack lines 509–510, 577–578; jest assertions `billing-bridge-stack.test.ts:345-406` — exactly three roles carry GetSecretValue, none but the API reads `callback-hmac`). Simulator role reads only its API key + the registry-entry callback secret (`nrm-simulator-stack.ts:187-193`; jest assertion `nrm-simulator-stack.test.ts:95-106` — never the receiver secret). Simulator signs with the registry secret (`nrm_simulator/callback.py`); the two legs use distinct secrets | **Yes** |
| T-11 SSRF | Bridge fetches no caller-supplied URL — `HttpHubSeam`/`RegistryResolver`/`CatalogClient` target only the fixed `GALAXY_HUB_URL`/`GALAXY_PRODUCT_CATALOG_URL` stack config; redirects not followed (`_NoRedirect`); hub's delivered SSRF guard covers the registry-resolved target. Simulator `url_guard`: https-only; IP literals + every resolved address checked against private/loopback/link-local/metadata/unspecified/multicast (covers 127/8, 10/8, 172.16/12, 192.168/16, 169.254/16 incl. IMDS, fc00::/7, ::1, fe80::/10 via `ipaddress` properties); **fail closed** on resolution failure or malformed resolver answers; re-run at config-write (`router._put_config_core:404`) **and every send** (`callback.send_signed_callback:114`); redirects not followed at send | **Yes** (SEC-01 is the one input-validation gap on the bridge side; the guard itself is sound) |
| T-12 secrets | M2M: secret read from Secrets Manager at run time, token cached (not the secret), error path names only the exception type, request body carrying the secret never echoed (`m2m.py:98`); receiver/API-key/registry secrets read at run time, never logged or returned (`_config_resource` projects config without any secret); `assert_no_secrets` on every outbox row (py-common `OutboxWriter`, delivered); `last_error`/fallout `reason` carry classified hub errors only; `X-Correlation-Id` substituted via `resolve_correlation_id` (never echoed raw — router + consumer); secrets grep clean | **Yes** |
| T-13 input validation / mass assignment | Closed Pydantic models (`extra="forbid"`) on `BillingInstructionCreate` + refs; contract `additionalProperties: false` (5 schemas); `@type` pinned; per-kind required-field rules; `state`/`id`/`attempts` in a create payload → 400 naming the key; paging bounds (offset ≥ 0, limit 1–1000); `fields=` allowlist (unknown → 400, post-query projection — never in SQL); simulator config keys closed (`_CONFIG_MUTABLE_KEYS`), scenario enum, numeric bounds, `failureRate` 0–100; parameterized SQL only; no `eval`/`exec`; safe deserialization (`json.loads` only) | **Yes** |
| T-14 billingAccountId verbatim (m-0778) | Recorded **verbatim** at every write: `accept.py:390/428/439` (instruction + billing state), surfaced as-is in `instruction_to_resource` and the event bodies; never invented, normalized or mutated; the verify-vs-party-account decision is resolved in the threat model (T-14: accepted showcase risk, option (a) deferred) | **Yes** |
| T-15 simulator not a production path | Control API `/_sim/nrm/*` behind handler-side Cognito JWT + delivered `admin` role (`_require_admin`, fail closed); data API behind `X-Api-Key` (constant-time compare, `router._api_key_ok`); simulator state table simulator-owned (no bridge access); no M2M client, no hub events; deployed dev-only; registry `mode: simulator` | **Yes** |
| T-16 least-privilege IAM | Per-function grants verified in both stacks: API (DSQL + VP on the policy-store ARN + 5 idempotency verbs + 2 scoped secret paths), consumer (DSQL + M2M secret only + SQS Receive/Delete on queue+DLQ), sweeper (DSQL + M2M secret only), migration (DSQL only), hub_caller seed (DSQL only — the receiver-secret ARN is a reference, never a value), simulator (state-table CRUD + 2 scoped secret paths); submitter role `sqs:SendMessage` on the queue ARN only (`grantSendMessages`, never a wildcard); queue SSL-only deny; `cdk-nag` clean (synth verified) | **Yes** |
| T-17 DLQ/sweeper replay safety | Consumer: permanent rejections acked, transient → batch item failure → redelivery → DLQ (maxReceiveCount 5); redrive re-runs the same accept handler under the UNIQUE guard; sweeper: guarded transitions or same-key idempotent hub calls, never creates/cancels, bounded page 50, per-instruction failure isolation | **Yes** |
| T-18 event payload leakage | Event bodies are the contract's TMF shape (ids, kinds, states, refs, timestamps, classified `lastError`); `assert_no_secrets` before every outbox row; exactly one event per committed transition, zero for rejected ones; retries within `sent` emit nothing | **Yes** |
| T-19 registry-resolution spoofing | Resolution via the hub management API (save-time validation + audit); named-Client `viewIntegrationSystem` permit (never a blanket Client grant); zero → 400 `BillingSystemNotRegistered` (no instruction), >1 → 400 `AmbiguousBillingSystem`, unreachable + no cache → 503; `system_id` stamped at dispatch — a later registry switch cannot redirect an in-flight instruction (`dispatch_instruction` uses the stamped `system_id`) | **Yes** |
| T-20 prompt injection / agent overreach | N/A — no agents/MCP tools/UI in this change; seam recorded in the threat model | N/A |
| Correlation propagation | `X-Correlation-Id` resolved/substituted at every entry (router, consumer, sweeper generates per-instruction ids); propagated through hub `/invoke` + `/poll` (`correlationId`), outbox rows (`correlation_id`), and response headers (lower-cased, one casing convention) | **Yes** |
| Dependencies | `npm audit --omit=dev` 0 vulns; `pip-audit` no known vulns; no new runtime deps beyond the delivered set (`urllib`/`hmac`/`psycopg`/boto3 via py-common) | **Yes** |

## Notes (not findings)

- `scripts/register-nrm-simulator.py` (design Migration Plan step 4) does not
  exist yet — it is a **deploy-stage** task (tasks.md 10.1, devops-engineer);
  the registration must go through the hub management API (save-time SSRF
  validation + audit trail), never a hand-written DSQL insert (m-0380 lesson).
  Flagged here so the deploy stage does not skip it.
- The consumer/sweeper retain the M2M secret scope by design (the shared accept
  module dispatches + publishes on every path) — documented in the stack and
  consistent with TM-IS-04 (only the *callback* secret is dropped).
- Board: no open threads were addressed to `security-reviewer` at review time
  (`threads --open --to security-reviewer` → none). SEC-01/SEC-02 are posted
  as advisory minor findings to `backend-developer`.

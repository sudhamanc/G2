# Security review: add-appointment-flowback (code stage, fresh full re-review)

- **Stage:** review-security · **Reviewer:** security-reviewer · **Date:** 2026-12-28
- **Mode:** code — fresh, independent full re-review of the whole change against `factory/threat-model.md` (PASS, minor-only) and AGENTS.md §7/§8.6, on the current implementation digest `18cbe00044cad5ecd2964455880a9e26f1e4e2d7fe2dd278f7fdec874ebf21cd` and test receipt `6f0eec3b-4f9e-4958-87e4-5d3cc72f3059:1` (spec-validation receipt `6167c3f4-fa15-4493-b743-5437509c601e:1` per the refreshed test report).
- **Inputs:** prior `factory/review-security.md` (PASS at digest `23fdcfb7…57d7`, 2026-12-28), `factory/threat-model.md` (PASS), `factory/test-report.md` (refreshed this re-test, PASS), `proposal.md`, `specs/{integration-hub,project-management}/spec.md` (5 PM requirements / 14 scenarios incl. the landed native-mutation refusal requirement + 3 scenarios; 3 hub requirements / 8 scenarios), `design.md`, `contracts/{openapi,asyncapi}/integration-hub.yaml`, `contracts/openapi/project-management.yaml`, the delivered code/tests, board `m-4287` (test-engineer review-request; `m-4007` superseded).
- **Verdict: PASS** — no blocker, no major. The `main` merge that moved the implementation digest introduced **no change inside this change's scope** (verified by git diff; the only in-path edits are main's perf/test-infra commits, detailed in §2). Every security-relevant gate was re-run fresh at this digest and is green. One advisory minor is restated (adv-rc2-1, still accurate). All prior threat-model minors (tm-1…tm-4) remain resolved/closed.

## 1. Verdict rationale

This is a re-review forced by the digest move, not by any change to the delivered code. The implementation digest moved from `23fdcfb7…57d7` (prior PASS) to `18cbe000…f21cd` because `main` advanced with `3d768a93` (build/deploy/runtime perf) and `04985684` (roadmap Writes scoping), merged into the branch as `9ac002b8`, plus `03d4002e` (re-open of the archived change for post-merge re-verification). A file-level diff between the prior-PASS commit (`af57156a`) and HEAD (`03d4002e`) shows **no** change to any file this change delivered: `services/integration-hub/src/integration_hub/{notifications,receiver,registry,mappings,publish,ssrf}.py`, `services/project-management/src/project_management/{appointments,flowback_consumer,flowback}.py`, `contracts/**`, `tests/contract/**`, `packages/py-common/**`, `uv.lock`, `package-lock.json` are all byte-identical (empty diff). The only files touched inside the hub/PM paths come from main's perf commit and are not this change's artifacts: `health.py` (outbound health checks parallelized with a bounded `ThreadPoolExecutor(max_workers=min(8, n))` and order-preserving `zip(..., strict=True)` — `check_entry` itself, its SSRF-guarded outbound path and all auth logic unchanged), the two services' `conftest.py` (session-scoped moto backend, a pure test-infra speedup), `test_correlation_ratelimit.py` and `test_document_storage.py` (fixture re-plumbing for the session-scoped moto backend; no assertion or security-relevant behavior change). Every required mitigation for the new surface is therefore present in the delivered code exactly as verified at the prior PASS, and each security-relevant gate was re-run fresh here (§5) and is green: hub ingress authentication, the accept transaction, the D8 409 native-mutation guard, the tm-3 mass-assignment proof, the consumer's resolution + match-first ingestion, hub event production, parameterized SQL, no `eval`/`exec`, only the delivered sandboxed JSONata reachable from untrusted input, clean dependency audits, clean secret grep. No new attack surface beyond the enumerated ingress; no secrets, PII or customer data in logs, events, audit rows or step results (no durable steps exist in this change).

## 2. Changes since the prior PASS (digest `23fdcfb7…57d7`) and verification

The digest move came from the `main` merge `9ac002b8` (carrying `3d768a93` perf + `04985684` roadmap Writes) and the re-open commit `03d4002e`. Verified scope:

| Commit | What it touched | In this change's scope? |
|---|---|---|
| `3d768a93` (perf, via merge `9ac002b8`) | build/deploy/runtime perf across `apps/`, `infra/`, `packages/`, several `services/` (incl. `integration-hub/src/integration_hub/health.py` parallel health checks, `conftest.py` session-scoped moto, `test_correlation_ratelimit.py`, `test_document_storage.py`), `simulators/`, `tests/` | **No** — main-branch perf/test-infra; none of this change's delivered files touched (see below) |
| `04985684` (roadmap Writes) | `docs/roadmap/consolidate-requirements-and-close-stakeholder-gaps.md`, board messages | **No** — roadmap doc only |
| `03d4002e` (re-open) | change re-opened for post-merge re-verification (factory records) | **No** — factory records only |
| working tree (uncommitted) | `factory/test-report.md` (refreshed), `factory/log.md`, `.opencode/agents/*.md` (factory tooling), board messages | Factory records/tooling only — no production change |

`git diff af57156a..HEAD -- services/integration-hub/src/integration_hub/{notifications,receiver,registry,mappings,publish,ssrf}.py services/project-management/src/project_management/{appointments,flowback_consumer,flowback}.py contracts/ tests/contract/ packages/py-common/ uv.lock package-lock.json` → **empty**. The security-critical delivered code is byte-identical to the prior PASS. The `health.py` change was read in full: it parallelizes the existing per-entry health check with a bounded pool and preserves deterministic per-row update order; it does not alter authentication, the SSRF guard, or any flowback path. The cdk-nag posture (`infra/` only touched by main's perf tooling config, no policy change), frontend (`apps/` not this change's surface) and agent (`agents/` untouched) conclusions from the prior PASS stand.

## 3. Focus-area verification (current code, re-confirmed)

### 3.1 Hub notification ingress authentication (S-1 / S-5 / T-1) — unchanged, re-confirmed
`receiver.verify_inbound` dispatches on the entry's `callback.verification`: HMAC leg uses canonical `"<X-Galaxy-Timestamp>.<raw body>"`, `hmac.compare_digest`, absolute 5-minute window (`abs(time.time() - ts) > REPLAY_WINDOW_S`, `REPLAY_WINDOW_S = 300`, receiver.py:49,116,125); OAuth leg verifies the bearer against the pinned `tokenUrl` through `ssrf.validate_url(..., registered_host=...)` (receiver.py:162-163); no verification configured → 401. The notifications route calls the same helper, no second auth implementation; verification precedes mapping/transaction/publish. Ordering note (system lookup 404 before auth) is the delivered receiver pattern; bounded by API Gateway throttling (tm-2 documented posture).

### 3.2 The accept transaction (S-2 / D4 / I-1 / I-2 / D-1) — unchanged, re-confirmed
`_ingest` runs one OCC-retried DSQL transaction inserting the `hub_outbox` row (delivered `OutboxWriter`, `assert_no_secrets` over the full envelope before write, notifications.py:324) **plus** the `hub_notification` accepted row; unique key `(system_id, external_ref, notification_id)` enforced at commit (migration `0018_idx_hub_notification_dedupe_uq.sql:8-9`, no TOCTOU); unique violation → dedupe-hit branch → unconditional `200 duplicate`. Audit stores `payload_hash` (SHA-256) + correlation id, never the body. Raw vendor body never enters the envelope. 256 KB bound checked before any evaluation (`MAX_BODY_BYTES = 256 * 1024`, notifications.py:83) → `400 PayloadTooLarge`.

### 3.3 RC-1 closed ingress model and published shape — verified
`NotificationMapped` is closed (`extra="forbid"`) with the RC-1 tightening: `relatedParty: list[Participant] | None`, `relatedPlace: Place | None` (notifications.py:160-161); `Participant`/`Place` (`extra="forbid"`, notifications.py:104-122) match the PM consumer's closed `_Participant`/`_Place`. The asyncapi contract pins the same closed shape (`additionalProperties: false`, `required: [id, role]`, `minLength: 1` on `relatedParty`, contracts/asyncapi/integration-hub.yaml:442-447). A mapping that yields a malformed participant/place fails at ingress → `rejected_mapping` audit → `400 InvalidNotificationPayload`, zero envelopes.

### 3.4 RC-2 prefixed inbound mapping ref — verified (advisory residual, §6)
`_check_mapping_ref` with `require_prefix` (registry.py): for `inbound.notification.mapping` (create and PATCH via merged `validate_entry_payload`) a bare id raises `400 InvalidInput` naming `'<systemId>/<mappingId>'`; an existing mapping must be this system's and `direction == notification`; a not-yet-existing prefixed ref is still accepted; operation refs keep the delivered bare-id rule. No new bypass. Delivery-time resolution is unchanged (`mappings.resolve_active_mapping`, mappings.py:465-478); see §6 for the residual.

### 3.5 PM flowback (T-2 / T-3 / T-4 / E-2 / D6/D7/D8) — unchanged, re-confirmed
- **D8 409 guard** (appointments.py:481-495): sits **after** the Cedar `manageProjectData` decision (`_authorize_manage`, :469) and **before** any write transaction (`work`, :497); probe-read of the committed row (:463); `source == "external"` → 409 `StateConflict` naming system id + external reference; commits nothing, publishes no event. `source` immutable for the row's lifetime (absent from `APPOINTMENT_PATCHABLE`, :119, and from all UPDATE paths). Covers cancellation-as-status-patch. The guard suite (`test_appointment_flowback_guard.py`, 10 passed) pins the 3 landed spec scenarios plus the earlier external/native pins.
- **Mass assignment (tm-3):** closed `APPOINTMENT_PATCHABLE` (:119) excludes `source`/`sourceSystemId`/`sourceExternalRef`; `validate_patch_keys` 400s; `AppointmentPatch` `extra="forbid"`. Pinned parameterized over all three fields.
- **Consumer** (`flowback_consumer.py`): closed `FlowbackEventBody` with the same closed participant/place models; `projectRef` uuid-validated and resolved parameterized; `siteRef` verified to belong to the project; match-first by `(source_system_id, source_external_ref)` inside the transaction; pure policy re-validated against committed state at OCC-retry; forward-only lifecycle, closed rejection reasons, audit row in the same transaction, no event on rejection; consumer `eventId` dedupe claim released on transient failure; unique `event_id` rejection key.

### 3.6 Hub event production (S-3 / S-4 / E-1) — unchanged, re-confirmed
`build_envelope` sets `source = urn:galaxy:integration-hub`; publish boundary enforces `SOURCE_RE = ^urn:galaxy:[a-z0-9-]+$` (publish.py:83,146) and binds the Cedar `publishEvent` decision to `sourceComponent` (:293); hub `EventSpec.order_id = None` (no `orderid` extension; `orderid` required only on order-scoped events, publish.py:183); `systemid`/`externalid`/`correlationid` carried. Cedar permit `name/integrationHubPublishBinding` source-scoped to the dedicated publisher client (accepted residual: not event-type-scoped, consistent with delivered billing-bridge precedent).

### 3.7 Secrets, SSRF, dependencies, AI/frontend
- **Secrets:** M2M client secret read from Secrets Manager at run time (name/ARN only, never an env value); `assert_no_secrets` over every outbox/audit row (audit.py:486); audit hash-only; no full-payload logs; secret grep over the two changed packages → only legitimate references (variable/parameter names, ARN-pattern regex, OAuth form-body construction), no hardcoded values.
- **SSRF:** no new surface — the notification path makes no outbound call and fetches no caller-supplied URL; the only URL touched is the OAuth-leg `tokenUrl` through the delivered pinned guard (private/loopback/link-local incl. `169.254.169.254` rejected). The main-merge `health.py` change parallelizes the existing SSRF-guarded health check without altering the guard.
- **Dependencies:** `npm audit --omit=dev --audit-level=high` → 0 vulnerabilities; `pip-audit` over the exported no-dev set → no known vulnerabilities; root `uv.lock`/`package-lock.json` unchanged since the prior PASS.
- **Frontend / agents:** no `apps/**` or `agents/**` changes from this change — N/A (no token/localStorage/CSP surface; no MCP/agent work).

## 4. Threat-model mitigations verified

| Mitigation | Verified in code? | Where |
|---|---|---|
| Ingress authn (HMAC canonical + constant-time + absolute 5-min window; OAuth via SSRF guard; fail-closed order) | **yes** | receiver.py:49,116,125,162-163; notifications.py (route calls shared helper) |
| Hub-as-producer source binding (Cedar permit on dedicated client + `SOURCE_RE`, enforced `urn:` form) | **yes** | publish.py:83,146,293; events.py (hub source) |
| Exactly-once dedupe (transactional triple + outbox + consumer `eventId` + unique rejection key) | **yes** | notifications.py `_ingest`; migration 0018:8-9; flowback_consumer.py |
| Lifecycle forward-only + mutation refusal (D7/D8; `source` immutable; ADDED requirement landed) | **yes** | flowback.py; appointments.py:481-495; specs/project-management/spec.md (landed requirement) |
| Mass assignment (closed patchable set + `extra="forbid"` + test pin) | **yes** | appointments.py:119; guard tests |
| Scoping unchanged (delivered row-filter, zero new policy) | **yes** | D11; guard `test_unassigned_pm_gets_403_with_no_data` |
| RC-1 closed participant/place ingress = PM consumer shape = asyncapi closed shape | **yes** | notifications.py:104-122,160-161; flowback_consumer.py; asyncapi integration-hub.yaml:442-447 |
| RC-2 prefixed inbound mapping ref (create + PATCH), operation refs unchanged | **yes** | registry.py (`_check_mapping_ref`/`_check_inbound_mapping`) |
| Secrets handling (`assert_no_secrets` full envelope, hash-only audit, no full-payload logs, M2M secret never echoed) | **yes** | audit.py:486; notifications.py:324; m2m.py |
| SSRF (no new surface; OAuth leg pinned guard; health-check parallelization guard-preserving) | **yes** | receiver.py:162-163; ssrf.py; health.py (read in full) |
| DLQ replay safety (claim + release + unique rejection key + permanent acks) | **yes** | flowback_consumer.py; migration 0120 |
| Durable-wait isolation (route never reads/writes correlation store) | **yes** | notifications.py (no correlation import/use); design D1 |
| 256 KB bound before evaluation | **yes** | notifications.py:83 |
| Parameterized SQL / no eval / sandboxed templating only | **yes** | hub + PM repositories; mappings.py |
| cdk-nag clean / least-privilege IAM | **yes (unchanged since prior PASS)** | `infra/` policies untouched; prior `cdk synth` exit 0 with cdk-nag active |

## 5. Checks run (this review, in the assigned checkout)

| Check | Result |
|---|---|
| `evidence digest add-appointment-flowback` before review → `18cbe00044cad5ecd2964455880a9e26f1e4e2d7fe2dd278f7fdec874ebf21cd` (equals assigned); after review → same | PASS (unchanged) |
| `git diff af57156a..HEAD` scoped to this change's delivered files (hub notifications/receiver/registry/mappings/publish/ssrf, PM appointments/flowback_consumer/flowback, contracts/, tests/contract/, packages/py-common/, uv.lock, package-lock.json) → **empty**; only main-branch perf/test-infra files changed inside hub/PM paths (health.py, conftest.py ×2, test_correlation_ratelimit.py, test_document_storage.py), each read and confirmed security-neutral | PASS (merge introduced no in-scope change) |
| Working tree in scope → only `factory/test-report.md` + `factory/log.md` (+ `.opencode/agents/*.md` tooling, board messages) modified; no production/contract/spec/design/tasks/test file dirty | PASS |
| `services/integration-hub`: `pytest tests/test_notifications.py tests/test_registry.py -q` → **75 passed** (ingress + registry) | PASS |
| `services/integration-hub`: full `pytest -q` → **383 passed** | PASS |
| `services/project-management`: `pytest tests/test_appointment_flowback_guard.py -q` → **10 passed** (D8 guard + mass-assignment pins) | PASS |
| `services/project-management`: full `pytest -q` → **790 passed** (162 warnings = RC-A8, code-reviewer's advisory) | PASS |
| `tests/contract/test_appointment_flowback_contract.py` (`uv run --with schemathesis`) → **11 passed** | PASS |
| `npx openspec validate add-appointment-flowback --strict` → "Change 'add-appointment-flowback' is valid" | PASS |
| `npm audit --omit=dev --audit-level=high` → **0 vulnerabilities** | PASS |
| `uv export --no-emit-project --no-dev \| uvx pip-audit -r /dev/stdin --no-deps` → **no known vulnerabilities** | PASS |
| Secret grep over `services/integration-hub/src` and `services/project-management/src` → only legitimate references (parameter/variable names, ARN-pattern regex, OAuth form-body construction); no hardcoded secret values | PASS |
| Spot-checks: D8 guard placement (Cedar → 409 → transaction), receiver replay window/HMAC/SSRF, closed `Participant`/`Place`, 256 KB bound, adv-rc2-1 citations (mappings.py:465-478, notifications.py:569,582) | PASS |
| `redocly lint` + `@asyncapi/cli bundle/validate` | SKIP — `contracts/**` byte-identical since the prior PASS (empty diff); prior runs valid (2 pre-existing projectAcceptance warnings; asyncapi 0 errors/0 warnings/1 info) |
| No `apps/**` or `agents/**` changes from this change → N/A | SKIP (no surface) |

## 6. Findings

**No blocker or major finding.**

### Advisory minor (allows PASS)

| id | Severity | Disposition | Finding | file:line | Owner |
|---|---|---|---|---|---|
| adv-rc2-1 | minor | advisory | **RC-2 residual — forward-looking inbound declaration does not bind delivery-time ownership (re-verified still accurate).** The RC-2 fix correctly rejects bare inbound mapping refs and checks ownership/direction for an **existing** mapping, but `mappings.resolve_active_mapping` (mappings.py:465-478) still strips the prefix (`ref.split("/", 1)[1] if "/" in ref else ref`) and resolves by `mapping_id` alone via `repository.load_active_mapping(conn, mapping_id)`, and `receive_notification` (notifications.py:569,582) does not assert `mapping["system_id"] == system_id` or `mapping["direction"] == "notification"`. So a forward-looking declaration `A/m1` (accepted before `m1` exists) can still resolve to a mapping later created under another system B (hub mapping ids are globally unique). Impact contained: registry edits and mapping authoring require management JWT + Cedar (trusted-internal, TB-5), and the closed `NotificationMapped` model still gates the output (worst case: a `400`/audit or an event shaped by another registered system's trusted mapping). Optional fix: assert `mapping["system_id"] == system_id` and `mapping["direction"] == "notification"` on the resolved row in `receive_notification`, or document the residual as accepted in design/contract. | `services/integration-hub/src/integration_hub/mappings.py:465-478`, `services/integration-hub/src/integration_hub/notifications.py:569,582`, `services/integration-hub/src/integration_hub/registry.py` (`_check_inbound_mapping`) | backend-developer |

### Threat-model carry-forwards — all resolved

| id | Severity | Status | Owner |
|---|---|---|---|
| tm-1 | minor | **Resolved + closed** — ADDED requirement "Native mutations of externally sourced appointments are refused" + 3 scenarios landed (`specs/project-management/spec.md`); verified against the D8 guard and the 3 passing scenario tests (P12–P14); `m-1756` verified and closed by the raiser. | product-analyst |
| tm-2 | minor | **Resolved/closed** (prior review) — accepted rate-limit posture documented in `services/integration-hub/README.md`. | backend-developer |
| tm-3 | minor | **Resolved/closed** (prior review) — mass-assignment proof delivered + pinned. | backend-developer |
| tm-4 | minor | **Resolved/closed** (prior review) — `hub_outbox` in `GALAXY_OUTBOX_TABLES`; alarm table-agnostic; deploy-stage confirmation on the operator gate. | devops-engineer |

### Observations (non-findings)

- **Digest move is scope-neutral:** the `main` merge (`9ac002b8`, carrying `3d768a93` perf + `04985684` roadmap Writes) and the re-open commit `03d4002e` touched no file this change delivered; the delivered security-relevant code is byte-identical to the prior PASS. Confirmed by file-level diff (§2). The in-path edits from main's perf commit (`health.py` parallel health checks, session-scoped moto conftests, two fixture re-plumbings) were each read and are security-neutral; they are main's artifacts, not this change's.
- **At-least-once publish residual (documented, accepted):** under concurrent re-delivery the unique key admits one winner and losers' best-effort republish can duplicate the envelope on the bus — the documented at-least-once guarantee with consumer `eventId` dedupe as the final layer. Not a defect; concurrency leg is deploy-gated.
- **Deploy-gated evidence waived by the human operator (2026-12-28):** the dev release and smoke DoD item was waived; concurrent dedupe, registration idempotency, `hub_outbox` quarantine alarm, latency and the 7 dev-suite legs are recorded as waived and stay out of this review's scope.
- **Code review already re-run at the prior digest:** `factory/review-code.md` (board `m-4017`) PASSed at digest `23fdcfb7…` with the same scope verification; its advisory follow-ups (RC-A1..A8) are the code reviewer's, not security findings.

## 7. Board record

- **`m-4287`** (test-engineer review-request, addressed to code-reviewer + security-reviewer): acked and answered with this verdict — fresh full security re-review at digest `18cbe000…` / testRun `6f0eec3b…:1` = **PASS**; scope verified unchanged; all gates re-run green.
- **`m-4007`** (superseded earlier review-request at digest `23fdcfb7…`): noted; answered by the prior PASS and superseded by `m-4287`.
- **`adv-rc2-1`** (RC-2 residual, advisory minor, backend-developer): re-verified still accurate this review; stands as a non-actionable advisory (prior board message remains; not re-posted).
- Prior minors `m-1757`/`m-1758`/`m-1759` and tm-1 (`m-1756`) remain closed per the handoff and the prior report.

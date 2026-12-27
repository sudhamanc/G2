# Security review: add-appointment-flowback (code stage, re-review)

- **Stage:** review-security · **Reviewer:** security-reviewer · **Date:** 2026-12-27
- **Mode:** code — fresh, independent re-review of the whole change against `factory/threat-model.md` (PASS, minor-only) and AGENTS.md §7/§8.6, on the current implementation digest `4cb15f092da6834e91edc596a28938271fd02e673bda233d7b7de36e0f7f2d1b` and test receipt `4bd6bbd7-0eae-4fc0-ad77-063bd2bb0108:1`.
- **Inputs:** prior `factory/review-security.md` (PASS, 2026-12-19), `factory/threat-model.md`, `factory/test-report.md` (refreshed, PASS), `proposal.md`, `specs/{integration-hub,project-management}/spec.md` (5 PM requirements / 14 scenarios incl. the new native-mutation refusal requirement), `design.md` (Review dispositions recorded; HLD + LLD), `contracts/openapi/integration-hub.yaml`, `contracts/asyncapi/integration-hub.yaml`, the changed code/tests, board threads `m-1756` (verified+closed), `m-2204`/`m-2207` (RC-1/RC-2), `m-2934` (backend review-request), `m-3124` (test-engineer review-request).
- **Verdict: PASS** — no blocker, no major. Both RC fixes (RC-1/m-2207, RC-2/m-2204) and the tm-1 ADDED requirement are verified in the delivered code and tests. One advisory minor is recorded (RC-2 residual: delivery-time resolution does not re-assert mapping ownership for a forward-looking declaration; contained by the trusted-internal author boundary and the closed model). All prior threat-model minors (tm-1…tm-4) are now resolved/closed.

## 1. Verdict rationale

Every required mitigation for the new surface is present in the delivered code and re-verified here: hub ingress authentication (one shared `verify_inbound` — HMAC canonical string + constant-time compare + absolute 5-minute window, or pinned OAuth bearer through the SSRF guard; fail closed), the accept transaction (transactional dedupe triple — no TOCTOU; `assert_no_secrets` over the full envelope; raw vendor body never enters it; 256 KB bound before evaluation), the D8 409 native-mutation guard (after Cedar, before any transaction; `source` immutable; now backed by an ADDED spec requirement), the tm-3 mass-assignment proof, the consumer's resolution + match-first ingestion, and hub event production (boundary-enforced `urn:galaxy:integration-hub`, no `orderid`, correlation carried). Parameterized SQL throughout; no `eval`/`exec`; only the delivered sandboxed JSONata is reachable from untrusted input. Dependency audits clean; secret grep clean; no `infra/`, `apps/` or `agents/` change since the prior review (infra untouched; cdk-nag posture from the prior PASS stands). No new attack surface beyond the enumerated ingress; no secrets, PII or customer data in logs, events, audit rows or step results (no durable steps exist in this change).

## 2. Changes since the prior PASS (2026-12-19) and verification

The working-tree diff against base `a56c4409` since the prior review touches only: the two RFC reconciliation code files (`notifications.py`, `registry.py`), their tests, the two integration-hub contracts, `design.md`, `specs/project-management/spec.md`, docs/READMEs, `test-report.md`, `tasks.md`, the PM guard test and the dev-suite fixture. No change to `infra/`, `apps/`, `agents/`, `simulators/`, lockfiles, or the other service modules.

| Item | Owner (run) | Verification this review | Result |
|---|---|---|---|
| **tm-1**: ADDED requirement "Native mutations of externally sourced appointments are refused" (+3 scenarios) | product-analyst (70167845) | Requirement present at `specs/project-management/spec.md:86-106` with the three scenarios (external PATCH refused, external cancellation refused, native control succeeds). `npx openspec validate add-appointment-flowback --strict` → valid. Backed by guard tests (10 passed). Closes `m-1756`; thread verified + closed. | **Verified** |
| **RC-1 / m-2207**: hub `NotificationMapped` closed to the PM participant/place shape | backend-developer (90f3337a) | `Participant` (`id`/`role` required `min_length=1`, `name` optional, `extra="forbid"`) and `Place` (`id`/`name` optional, `extra="forbid"`), `notifications.py:104-126`; `NotificationMapped.relatedParty/relatedPlace` typed to them (`:160-161`), exactly the PM `_Participant`/`_Place` shape (`flowback_consumer.py:136-153`). `_mapped_to_event` dumps with `model_dump(exclude_none=True)` (`:275-281`) — valid inputs keep the same published shape (absent optional keys stay absent; PM consumer also dumps `exclude_none`). Malformed participant/place → 400 `InvalidNotificationPayload` + `rejected_mapping` audit + zero envelopes (`:609-621`; parameterized test). | **Verified** |
| **RC-2 / m-2204**: inbound `notification.mapping` requires the prefixed `<systemId>/<mappingId>` form | backend-developer (90f3337a) | `_check_mapping_ref(..., require_prefix=True)` (`registry.py:336-362`); pass-through for `inbound.notification.mapping` on create (`:624-630`) and on PATCH via `validate_entry_payload(merged)` (`:837`) + `_check_inbound_mapping` (`:840-845`); bare id → 400 `InvalidInput` naming the required form. Operation `requestMapping`/`responseMapping` refs keep accepting bare ids. Not-yet-existing prefixed declaration accepted; existing mapping ownership + `direction == notification` enforced (`:634-661`). Delivery-time resolution unchanged (`mappings.resolve_active_mapping`, `mappings.py:465-478`). No new bypass/regression. Residual noted as advisory (§6). | **Verified (advisory residual)** |
| **Contract/design reconciliation** (prefixed-ref wording, closed asyncapi shapes, `PayloadTooLarge` prose, D8 disposition) | technical-designer (410fd53f) | `contracts/asyncapi/integration-hub.yaml`: `relatedParty` items `additionalProperties:false`/`required:[id,role]`/`minLength:1`; `relatedPlace` `additionalProperties:false`/optional `id`,`name`. `contracts/openapi/integration-hub.yaml`: step 3 now `400 reason PayloadTooLarge`; `InboundNotificationConfig` prefixed-ref wording. Matches code. Contract flowback suite 11 passed. | **Verified** |
| **Docs/runbook/demo** refresh | tech-writer (3c692224) | Doc diff grep for secret values → clean (only `assert_no_secrets`/transport-layer prose). No code paths changed. | **Verified** |
| **Test refresh** (22 scenarios, 3 new D8 tests, fixture fixes m-2216/m-3095) + tasks reformat (deploy task → operator gate, `stages.deploy=false`) | test-engineer (4bd6bbd7), delivery-planner | Traceability matrix refreshed (5 PM req / 14 scenarios + 3 hub req / 8 scenarios = 22). 3 new D8 tests present and green; fixture fixes in dev suite (7 skipped by default, `@pytest.mark.cloud`). Not security-relevant beyond traceability. | **Verified** |

## 3. Focus-area verification (current code)

### 3.1 Hub notification ingress authentication (S-1 / S-5 / T-1) — unchanged, re-confirmed
`receiver.verify_inbound` dispatches on the entry's `callback.verification`: HMAC leg uses canonical `"<X-Galaxy-Timestamp>.<raw body>"`, `hmac.compare_digest`, absolute 5-minute window (`abs(time.time() - ts) > REPLAY_WINDOW_S`, `REPLAY_WINDOW_S = 300`, receiver.py:49,116,125); OAuth leg verifies the bearer against the pinned `tokenUrl` through `ssrf.validate_url(..., registered_host=...)` + `PinnedHttpClient` (receiver.py:137-165); no verification configured → 401. The notifications route calls the same helper (`notifications.py:543`), no second auth implementation; verification precedes mapping/transaction/publish; route is `tmf_handler(exempt=True)` for the same reviewed reason. Ordering note (system lookup 404 before auth) is the delivered receiver pattern; bounded by API Gateway throttling (tm-2 documented posture).

### 3.2 The accept transaction (S-2 / D4 / I-1 / I-2 / D-1) — unchanged, re-confirmed
`_ingest` (`notifications.py:315-375`) runs one OCC-retried DSQL transaction inserting the `hub_outbox` row (delivered `OutboxWriter`, `assert_no_secrets` over the full envelope before write) **plus** the `hub_notification` accepted row; unique key `(system_id, external_ref, notification_id)` enforced at commit (no TOCTOU); unique violation → dedupe-hit branch → unconditional `200 duplicate`. Audit stores `payload_hash` (SHA-256) + correlation id, never the body (`:204-255`). Raw vendor body never enters the envelope (`_mapped_to_event` builds solely from the closed-model fields, `:258-289`). 256 KB bound checked before any evaluation (`:546-551`) → `400 PayloadTooLarge`.

### 3.3 RC-1 closed ingress model and published shape — verified
`NotificationMapped` is closed (`extra="forbid"`) with the RC-1 tightening: `relatedParty: list[Participant] | None`, `relatedPlace: Place | None` (`:160-161`), `Participant`/`Place` matching the PM consumer's `_Participant`/`_Place` (`flowback_consumer.py:136-153`). `_mapped_to_event` emits `model_dump(exclude_none=True)` (`:275-281`), so a valid participant/place keeps the contract shape (absent optional keys stay absent; the PM consumer also dumps `exclude_none`). A mapping that yields a malformed participant/place now fails at step 6 → `_audit_rejection` (rejected_mapping) → `400 InvalidNotificationPayload`, zero envelopes (verified in code `:609-621` and by the 4-case parametrized test). The accept-vs-reject divergence is closed.

### 3.4 RC-2 prefixed inbound mapping ref — verified (advisory residual, §6)
`_check_mapping_ref` gains `require_prefix` (`registry.py:336-362`): for `inbound.notification.mapping` (create `:624-630`, PATCH via merged `validate_entry_payload` `:837`) a bare id raises `400 InvalidInput` naming `'<systemId>/<mappingId>'`; an existing mapping must be this system's and `direction == notification` (`_check_inbound_mapping`, `:634-661`); a not-yet-existing prefixed ref is still accepted; operation refs keep the delivered bare-id rule. No new bypass: the prefixed form's system part must equal the entry id (`:351`), and PATCH re-runs the whole-shape validation. Delivery-time resolution is unchanged (`mappings.resolve_active_mapping` strips the prefix and resolves by `mapping_id` alone, `mappings.py:465-478`); see §6 for the residual.

### 3.5 PM flowback (T-2 / T-3 / T-4 / E-2 / D6/D7/D8) — unchanged, re-confirmed
- **D8 409 guard** (`appointments.py:472-495`): sits after the Cedar `manageProjectData` decision (`:469`) and before any write transaction; probe-read of committed row; `source == "external"` → 409 `StateConflict` naming system id + external reference; commits nothing, publishes no event. `source` immutable for the row's lifetime (absent from `APPOINTMENT_PATCHABLE`, `:119`, and from all UPDATE paths). Covers cancellation-as-status-patch (any PATCH is refused). The guard test suite (`test_appointment_flowback_guard.py`, 10 passed) pins the 3 new spec scenarios (external confirmed window PATCH → 409 with message naming `ext-sched`/`ext-appt-1`, record + source unchanged, zero events/outbox; external `status: cancelled` → 409, remains `confirmed`, no `cancelled_at`, zero events; native `initialized` reschedule → 200 new window, state unchanged, zero events) plus the earlier external/native pins.
- **Mass assignment (tm-3):** closed `APPOINTMENT_PATCHABLE` (`:119`) excludes `source`/`sourceSystemId`/`sourceExternalRef`; `validate_patch_keys` (`:248-253`) 400s; `AppointmentPatch` `extra="forbid"`. Pinned parameterized over all three fields.
- **Consumer** (`flowback_consumer.py`): closed `FlowbackEventBody` (`:157-165`) with the same closed participant/place models; `projectRef` uuid-validated and resolved parameterized; `siteRef` verified to belong to the project; match-first by `(source_system_id, source_external_ref)` inside the transaction; pure policy re-validated against committed state at OCC-retry; forward-only lifecycle, closed rejection reasons, audit row in the same transaction, no event on rejection; consumer `eventId` dedupe claim released on transient failure; unique `event_id` rejection key. Unchanged since the prior PASS.

### 3.6 Hub event production (S-3 / S-4 / E-1) — unchanged, re-confirmed
`build_envelope` sets `source = urn:galaxy:integration-hub`; publish boundary enforces `SOURCE_RE = ^urn:galaxy:[a-z0-9-]+$` (`publish.py:83`) and binds the Cedar `publishEvent` decision to `sourceComponent` (`:293`); hub `EventSpec.order_id = None` (no `orderid` extension); `systemid`/`externalid`/`correlationid` carried. Cedar permit `name/integrationHubPublishBinding` source-scoped to the dedicated publisher client (accepted residual: not event-type-scoped, consistent with delivered billing-bridge precedent).

### 3.7 Secrets, SSRF, dependencies, AI/frontend
- **Secrets:** M2M client secret read from Secrets Manager at run time (name/ARN only, never an env value); failure path names only the exception type; `assert_no_secrets` over every outbox/audit row; audit hash-only; no full-payload logs; secret grep over the two changed packages → only legitimate references (variable names, ARN pattern, comments), no hardcoded values.
- **SSRF:** no new surface — the notification path makes no outbound call and fetches no caller-supplied URL; the only URL touched is the OAuth-leg `tokenUrl` through the delivered pinned guard (private/loopback/link-local incl. `169.254.169.254` rejected).
- **Dependencies:** `npm audit --omit=dev --audit-level=high` → 0 vulnerabilities; `pip-audit` over the exported no-dev set → no known vulnerabilities; `uv.lock`/`package-lock.json` unchanged since base.
- **Frontend / agents:** no `apps/**` or `agents/**` changes — N/A (no token/localStorage/CSP surface; no MCP/agent work).

## 4. Threat-model mitigations verified

| Mitigation | Verified in code? | Where |
|---|---|---|
| Ingress authn (HMAC canonical + constant-time + absolute 5-min window; OAuth via SSRF guard; fail-closed order) | **yes** | receiver.py:49,67-190; notifications.py:543; router.py:802-804 |
| Hub-as-producer source binding (Cedar permit on dedicated client + `SOURCE_RE`, enforced `urn:` form) | **yes** | integration-hub-stack.ts (65d3aa70, unchanged); publish.py:83,293; events.py:117 |
| Exactly-once dedupe (transactional triple + outbox + consumer `eventId` + unique rejection key) | **yes** | notifications.py:315-411; migrations 0018/0019/0120; flowback_consumer.py:172-203 |
| Lifecycle forward-only + mutation refusal (D7/D8; `source` immutable; ADDED requirement now present) | **yes** | flowback.py:84-101,198-285; appointments.py:472-495; specs/project-management/spec.md:86-106 |
| Mass assignment (closed patchable set + `extra="forbid"` + test pin) | **yes** | appointments.py:119,248-253; guard tests |
| Scoping unchanged (delivered row-filter, zero new policy) | **yes** | D11; guard `test_unassigned_pm_gets_403_with_no_data` |
| RC-1 closed participant/place ingress = PM consumer shape | **yes** | notifications.py:104-126,160-161,275-281,609-621; flowback_consumer.py:136-153 |
| RC-2 prefixed inbound mapping ref (create + PATCH), operation refs unchanged | **yes** | registry.py:336-362,624-630,634-661,837-845 |
| Secrets handling (`assert_no_secrets` full envelope, hash-only audit, no full-payload logs, M2M secret never echoed) | **yes** | events.py; notifications.py:204-255; m2m.py |
| SSRF (no new surface; OAuth leg pinned guard) | **yes** | receiver.py:137-165; ssrf.py |
| DLQ replay safety (claim + release + unique rejection key + permanent acks) | **yes** | flowback_consumer.py:489-523,583-635; migration 0120 |
| Durable-wait isolation (route never reads/writes correlation store) | **yes** | notifications.py (no correlation import/use); design D1 |
| 256 KB bound before evaluation | **yes** | notifications.py:83,546-551 |
| Parameterized SQL / no eval / sandboxed templating only | **yes** | hub + PM repositories; mappings.py |
| cdk-nag clean / least-privilege IAM | **yes (unchanged since prior PASS)** | `infra/` untouched since base; prior `cdk synth` exit 0 with cdk-nag active |

## 5. Checks run (this review, in the assigned checkout)

| Check | Result |
|---|---|
| `evidence digest add-appointment-flowback` before review → `4cb15f092da6834e91edc596a28938271fd02e673bda233d7b7de36e0f7f2d1b`; after review → same | PASS (unchanged) |
| `services/integration-hub`: `pytest tests/test_notifications.py -q` → **23 passed**; `pytest tests/test_registry.py -q` → **52 passed**; full suite `pytest -q` → **383 passed** | PASS |
| `services/project-management`: `pytest tests/test_appointment_flowback_guard.py -q` → **10 passed**; full suite `pytest -q` → **790 passed** | PASS |
| `tests/contract/test_appointment_flowback_contract.py` → **11 passed** | PASS |
| `npx openspec validate add-appointment-flowback --strict` → "Change 'add-appointment-flowback' is valid" | PASS |
| `npm audit --omit=dev --audit-level=high` → **0 vulnerabilities** | PASS |
| `uv export --no-emit-project --no-dev \| uvx pip-audit -r /dev/stdin --no-deps` → **no known vulnerabilities** | PASS |
| Secret grep over `services/integration-hub/src` and `services/project-management/src` → only legitimate references (ARN builder, variable/parameter names, comments); no hardcoded secret values | PASS |
| Doc-diff grep for secret values → clean (only `assert_no_secrets`/transport-layer prose) | PASS |
| `git diff a56c4409 --stat -- infra/ uv.lock package-lock.json` → empty (infra/lockfiles unchanged since prior review) | PASS |
| No `apps/**` or `agents/**` changes → N/A | SKIP (no surface) |

## 6. Findings

**No blocker or major finding.**

### Advisory minor (allows PASS)

| id | Severity | Disposition | Finding | file:line | Owner |
|---|---|---|---|---|---|
| adv-rc2-1 | minor | advisory | **RC-2 residual — forward-looking inbound declaration does not bind delivery-time ownership.** The RC-2 fix correctly rejects bare inbound mapping refs and checks ownership/direction for an **existing** mapping, but `mappings.resolve_active_mapping` (`mappings.py:465-478`) still strips the prefix and resolves by `mapping_id` alone, and `receive_notification` (`notifications.py:569`) does not assert `mapping["system_id"] == system_id` or `mapping["direction"] == "notification"`. So a forward-looking declaration `A/m1` (accepted before `m1` exists) can still resolve to a mapping later created under another system B (hub mapping ids are globally unique), i.e. the exact forward-looking collision m-2204 described is only format-tightened, not ownership-bound at delivery time. The code comment at `registry.py:640-642` ("the resolved mapping id cannot later belong to another system") overstates this. Impact contained: registry edits and mapping authoring require management JWT + Cedar (trusted-internal, TB-5), and the closed `NotificationMapped` model still gates the output (worst case: a `400`/audit or an event shaped by another registered system's trusted mapping). Optional fix: assert `mapping["system_id"] == system_id` and `mapping["direction"] == "notification"` on the resolved row in `receive_notification` step 5, or document the residual as accepted in design/contract. | `services/integration-hub/src/integration_hub/mappings.py:465-478`, `services/integration-hub/src/integration_hub/notifications.py:569`, `services/integration-hub/src/integration_hub/registry.py:640-642` | backend-developer |

### Threat-model carry-forwards — all resolved

| id | Severity | Status | Owner |
|---|---|---|---|
| tm-1 | minor | **Resolved + closed** — ADDED requirement + 3 scenarios landed (`specs/project-management/spec.md:86-106`); verified against the D8 guard and 3 new passing scenario tests; `m-1756` verified and closed by the raiser. | product-analyst |
| tm-2 | minor | **Resolved/closed** (prior review) — accepted rate-limit posture documented in `services/integration-hub/README.md`. | backend-developer |
| tm-3 | minor | **Resolved/closed** (prior review) — mass-assignment proof delivered + pinned. | backend-developer |
| tm-4 | minor | **Resolved/closed** (prior review) — `hub_outbox` in `GALAXY_OUTBOX_TABLES`; alarm table-agnostic; deploy-stage confirmation on the operator gate. | devops-engineer |

### Observations (non-findings)

- **Contract prose nit (prior review):** fixed — `receiveNotification` step 3 now names `400 reason PayloadTooLarge`, matching the response table and code (`notifications.py:546-551`).
- **At-least-once publish residual (documented, accepted):** under concurrent re-delivery the unique key admits one winner and losers' best-effort republish can duplicate the envelope on the bus — the documented at-least-once guarantee with consumer `eventId` dedupe as the final layer. Not a defect; concurrency leg is deploy-gated.
- **Deploy automation:** `tasks.md` task 11.1 replaced by a non-task operator gate (`stages.deploy=false`); live latency/dedupe/quarantine-alarm evidence remains deploy-gated (out of this review's scope).

## 7. Board record

- **`m-1756`** (tm-1, red-flag raised by security-reviewer): product-analyst landed the ADDED requirement + 3 scenarios (reply `m-2879`, thread marked fixed). Verified against `specs/project-management/spec.md:86-106`, the D8 guard and the 3 new passing scenario tests; **verified and closed by the raiser**.
- **`adv-rc2-1`** (RC-2 residual, advisory minor, backend-developer): posted as a non-actionable advisory board message with refs and evidence.
- `m-2204`/`m-2207` (RC-1/RC-2, raised by code-reviewer): implementation verified this review; closure is the raiser's (code-reviewer). `m-2934`/`m-3124` review-requests: risky spots covered above.

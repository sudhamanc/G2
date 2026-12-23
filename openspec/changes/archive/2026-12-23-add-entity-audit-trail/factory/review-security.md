# Security review: add-entity-audit-trail (code stage)

- **Stage:** review-security · **Reviewer:** security-reviewer · **Date:** 2026-12-17
- **Mode:** code — reviewed the delivered implementation (build groups 4–6 @ `3f605e11` + `aca51013`, TEST-AUD-1/2 fixes @ `9a652b2a` + `49b07028`, HEAD `08ddf33a`) against `factory/threat-model.md` (PASS, minor-only) and AGENTS.md §8.6.
- **Inputs:** proposal.md, specs/{product-ordering,project-management,orchestration}/spec.md, design.md, factory/threat-model.md, factory/test-report.md (PASS, regression re-test `49b07028`), contracts/openapi/{product-ordering,project-management,orchestration}.yaml, board m-2109 (test-engineer adjudication request), m-2111 (factory decision), m-2087/m-2088/m-2106/m-2107 (design/build rulings).
- **Scope note:** group 7 (additive infra — IAM grants, the `viewProductOrderData` Cedar policy + permit, config) is held behind the migration-CR fix and NOT yet built. This review covers the backend security posture (groups 4–6). The infra legs are **pending** — a follow-up review covers the IAM/Cedar grants and `cdk-nag`; this review does not fail over the pending infra (the read gate fails closed without it — see §3.5).
- **Verdict: PASS** — no blocker, no major. Minor observations recorded (no fix required; §5).

## 1. Verdict rationale

Every threat-model mitigation required at build time (V-1…V-6, T-1…T-5, I-1…I-4, D-1/D-2, E-1/E-2, S-1/S-2) is verified **in the delivered code**, not just in tests. The two test-stage defects (TEST-AUD-1 major, TEST-AUD-2 minor) are correctly fixed and regression-pinned. Append-only enforcement is router/code-side and complete; the audit write is atomic with the state change and fail-closed on secret leak; actor attribution is unspoofable; read authorization is fail-closed on all three components; no secrets, PII-by-default or new exposure surface beyond the enumerated read-only collections. Dependency audits clean (`npm audit --omit=dev` → 0 vulnerabilities; `pip-audit` over the exported no-dev dependency set → no known vulnerabilities). Secret-pattern grep over the audit modules and read surfaces: clean.

## 2. TEST-AUD-1 severity adjudication (m-2109 / m-2111)

The factory ruled TEST-AUD-1 a genuine spec violation, now fixed. **I confirm the severity call: the test-engineer's "major" rating was correct.** The orchestration spec carries a SHALL ("jeopardy changes (raised, cleared) SHALL each produce an audit entry … the failure or timer context for system-raised jeopardy"), and the wait-timeout raise-jeopardy durable step (`item_execution._make_raise_jeopardy`) was a reachable path that wrote the flag + outbox event but no audit entry — a silent audit gap on the change's core control ("no silent audit gaps"). The mitigating context (no delivered seed pattern sets `jeopardyAfter`; the design's own hook table omitted the site) made it borderline in *impact*, but the spec violation was real and the V-6 completeness sweep is exactly the control that should catch it — downgrading it would weaken that control's authority. The fix (commit `9a652b2a`: one `AuditWriter.write` inside the step's existing DSQL transaction, actual prior jeopardy flag, system actor, timer context) + the design hook-table row (`49b07028`) resolve it; pinned by `test_wait_timeout_raise_jeopardy_is_audited` (durable-runner regression, PASSED). Adjudication posted in-thread on m-2109.

## 3. Focus-area verification (delivered code)

### 3.1 Audit read surfaces — four levels, authorize-before-resolution (TEST-AUD-2)

**Verified — structural, in the delivered code.**

- **product-ordering** (`orders.py:list_audit_record`): validation order is `fields=`/filter validation (400) → `authorize(viewProductOrderData)` (403/503, fail closed) → entity existence (404) → query (200). The existence check (`repository.audit_entity_exists` — order uuid/external_id, item_key, OR ≥1 audit row for the reject-only case) runs **after** authorization, so a denied caller never reaches it. Handler wrapped `tmf_handler(auth=auth_config())`.
- **orchestration** (`reads.py:list_audit_records`): same order — `fields=`/filters (400) → `_authorize_view(viewOrchestrationData)` (403/503) → existence (404) → query. Handler wrapped with auth.
- **project-management** (`reads.py:list_audit_record`): **TEST-AUD-2 fixed** — the collection-level `readProjectData` decision (`_authorize_collection()`) now runs **before** entity resolution on the `entityId` leg (commit `9a652b2a`), so a policy-denied caller probing an unknown `entityId` gets **403, not 404** — no existence oracle. Then per-item ICA-09: resolve entity → parent project → `customer_external_id` (404 when unknown), then per-item `readProjectData` (403 unassigned, zero entries). Pinned by `test_denied_caller_probing_unknown_entity_gets_403_not_404` (PASSED); the existing 404 (PM + unknown) and 403 (PM + unassigned) legs unchanged.
- **Collection row-filter (PM):** without `entityId`, one collection decision + the assigned-project row-filter. `repository.audit_entity_ids_under_projects` resolves entity ids under the PM's assigned projects; an **empty** assigned-project list yields `entity_id = ANY('{}')` → matches nothing (verified in `repository.list_sites`/`list_tasks`/`list_ra_items`: `if project_ids is not None` appends the `ANY` clause even for an empty list) — **fail closed**, a PM with no assignments sees zero entries, never all.
- **`fields=`** is an allow-list post-query projection on all three (unknown attribute → 400; never reaches SQL text). Enum/datetime filters validated against the contract enums (400 on violation). Paging bounded (contract `limit` maximum 1000 po/pm, 100 orchestration; handler-side `parse_paging` rejects out-of-range with 400, no silent clamping).

### 3.2 Deny-path disclosure (401/403/503)

**Verified.** `galaxy_common.policy.authorize` returns **only** on an explicit ALLOW; a Cedar deny → 403, no decision producible (VP outage) → 503 (`DOWNSTREAM_UNAVAILABLE`), never open. All three read handlers authorize before any entry query, so no deny path reaches the data. The security suite (V-2, ×3 components) asserts a marker value appears nowhere in the 401/403/503 bodies. The router-side 405 refusal (`_audit_record_write_refusal`, all three routers) returns a static TMF `Error` message — no entry content, no existence disclosure; it runs no handler, no auth, writes nothing (the gateway Cognito authorizer covers the ANY-method route at deploy, so unauthenticated writes are refused 401 at the gateway before Lambda; the handler-side 405 is the second line for authenticated callers). 500s are contained (never exception text).

### 3.3 Audit write hooks — secrets/PII, redaction, secret guard, actor attribution

**Verified.**

- **Redaction (TM-1 finalized list, implemented verbatim):** `galaxy_common/audit.py:REDACTION_FIELD_PATTERNS` v1 includes the `email` pattern (covers `email`/`contactEmail`/`billingEmail`/…), telephone/phone/mobile/fax, `contactName`/`contact_name`, identity-document fields. Match semantics = **case-insensitive substring search of every key name at any depth** (pinned per m-1659/m-1731). `redact_values` replaces a matching key's value with `[redacted]` on **both** sides before the row is built; the real value appears nowhere. Addresses deliberately NOT redacted (demo requirement). Integration test pins `contactEmail` any depth both sides → `[redacted]`, address visible.
- **Secret guard (fail closed):** `AuditWriter.write` runs **redact → `assert_no_secrets` → parameterized INSERT**. A secret-shaped value raises `SecretLeakError`, aborting the **whole** state-change transaction — no silent audit gap, nothing at rest. Redaction runs **before** the guard by design (a secret-shaped value under a redacted key is redacted, never stored). Integration test pins a secret-shaped `description` PATCH → contained 500, description unchanged, **no audit row**. Entries **never enter the outbox** and are never published (no bus exposure); no durable steps added (no step-result exposure).
- **Actor attribution (T-5/S-1, no impersonation):** `resolve_actor` resolves from the **verified** `Caller` only — `user` → `(sub, human)`, `client` → `(client_id, system)`, no caller → component id as `system`; **never anonymous** (empty subject/component raises). The async intake consumer uses the deploy-time constant `GALAXY_ASYNC_INTAKE_SYSTEM_ID` (queue IAM-pinned to the CPQ simulator role; fallback = component id) — never a message attribute. Every one of the 46 `audit.write` call sites across the three services resolves its actor from `actor_for` / `system_actor` / `async_actor` / `resolve_actor` or a local variable/parameter that resolves to one (verified by reading the sites + the security suite's static AST sweep + the spoofed-header behavioural test). No caller-writable header, message attribute or request field feeds `actor_id`/`actor_type` anywhere.
- **No PII-by-default leakage:** the delivered write paths carry business fields only — item `newValues` = action/quantity/spec ref; order patch fields = dates/states/place/relatedParty/billingAccount refs; PM task owner = user id; site entries = siteCode/siteName/rolledUpStatus/dueDate; orchestration entries = states/jeopardy flags/timer context/stable reason codes. The reject entry carries `context {reasonCode}` (a stable code), never the rejection payload. The fallout-action context carries `failureReason`/`comment` — these mirror the **existing** fallout-task fields (`failure_reason`, `action_comment`), are operator/step domain values (not exception text introduced by this change), and free-text PII under unlisted key names is the accepted residual R-5 (change #9's data-driven classifier is the designed fix).

### 3.4 Completeness as a security control — tamper-evident / append-only

**Verified.**

- **Append-only, three places:** (a) contracts declare **GET only** on all three `auditRecord` collections (verified: no write operation in any of the three OpenAPI files; the PM `post:` at line 2029 belongs to the adjacent `/document` path, not `/auditRecord`); (b) the APIs are ANY-method proxy routes, so POST/PUT/PATCH/DELETE reach the handler and the new `auditRecord` dispatch family refuses them with a TMF-shaped `405` (`MethodNotAllowed`) — handler-side enforcement, tested explicitly per component (V-1); (c) **no UPDATE/DELETE code path or DDL exists** — `git grep` over `services/` + `packages/` for any UPDATE/DELETE against the three audit tables returns nothing. No admin override, no retention/delete machinery (deferred to OM-NFR-53).
- **Divergence impossibility (T-3):** the audit INSERT rides the **same connection and transaction** as the state change (mirroring `OutboxWriter`); OCC retries re-insert audit rows with the state; a failing audit INSERT (including a `SecretLeakError` abort) fails the whole state change. The reject entry is the single deliberate non-atomic case (a rejected order is never stored, so its entry rides its own short transaction inside the idempotent handler body — divergence impossible by construction; a replay never re-writes it).
- **Completeness (T-4 / V-6):** the V-6 sweep enumerates every `db.transaction(` mutating site across the three services; after the TEST-AUD-1 fix there are **zero unenumerated mutating sites** — everything is hooked, read-only, or a documented non-mutating/non-audited-entity site (test-report §2). Jeopardy raised/cleared (both the sweeper and the durable wait-timeout paths), item create/update, the durable-execution item transitions (m-2087 row) and the amendment/fallout classifications are all audited with the actual delivered states.
- **Data-layer caveat (R-1, accepted residual):** the table is not immutable at the DB level (pre-existing `dsql:DbConnect(Admin)`); tampering requires full IAM compromise of the component. Cryptographic trail integrity (hash chain / WORM) is a future change + ADR if ever required — not a gap in this one.

### 3.5 Authorization — fail-closed decisions

**Verified.** `readProjectData` (PM, ICA-09 per-item + collection), `viewOrchestrationData` (orchestration) and the new `viewProductOrderData` (product-ordering) all route through `galaxy_common.policy.authorize`, which returns only on explicit ALLOW (403 deny / 503 outage — never open). **Pending-infra note:** the `viewProductOrderData` Cedar action + its role permit are group 7 (held behind the migration-CR fix, not yet deployed). Until the permit lands, the product-ordering audit read **fails closed** (no permit → 403/503) — there is no window where the gate is open; the pending infra *widens* access to the intended roles, it never removes the gate. The follow-up infra review must confirm least-privilege (orderOperations + integrationEngineer only, **no M2M grant**) and `cdk-nag` cleanliness.

### 3.6 AGENTS.md §8.6 checklist

| Check | Result |
|---|---|
| Every API authenticated | **PASS** — all three `auditRecord` reads wrapped `tmf_handler(auth=auth_config())`; contracts carry a global `security:` (cognitoBearer) with **no operation-level override** (verified: no indented `security:` key in any of the three files); the 405 refusal writes nothing and discloses nothing. |
| Input validation at every boundary | **PASS** — `fields=` allow-list (400), enum filters validated (400), RFC 3339 datetime filters (400), bounded paging (400, no clamping), uuid path ids validated before query. |
| Parameterized SQL only | **PASS** — every audit query is `%s`-bound over fixed condition literals (`repository.list_audit_records` ×3, `audit_entity_exists`, `audit_entity_project_customer`, `audit_entity_ids_under_projects`); the only identifier interpolation is the `AuditWriter` table name, `re.fullmatch`-validated (no trailing-newline acceptance) and never request data. No `eval`/`exec`; no JSONata/templating reachable from new input. |
| Secrets only in Secrets Manager | **PASS** — secret-pattern grep over the audit modules + read surfaces: clean; `assert_no_secrets` fail-closed before every INSERT; entries never enter the outbox/bus; no new secret, no model API key touched. |
| cdk-nag / IAM least privilege | **PENDING** — group 7 infra held behind the migration-CR fix (not yet built); follow-up review covers the IAM grants + Cedar policy + `cdk-nag`. The read gate fails closed without it (§3.5). |
| Frontend | **N/A** — no UI change in this change (read surfaces are API-only; Studio/Portal audit views ride a later change). |
| Agents / MCP tools | **DEFERRED (recorded)** — the two `get_audit_history` MCP tools ride the agent track (roadmap #10/#13); V-4 (caller's own token through AgentCore Gateway) is a forward obligation for those changes, not this one. No agent exists in this change. |
| Dependency audits | **PASS** — `npm audit --omit=dev` → 0 vulnerabilities; `pip-audit` over `uv export --no-dev` → no known vulnerabilities. |

## 4. Threat-model mitigations verified

| Item | Verified in delivered code? |
|---|---|
| T-1 append-only (router 405, no write op, no UPDATE/DELETE path) | **Yes** — §3.4 |
| T-2 data-layer tampering (R-1 residual) | Accepted residual — §3.4 |
| T-3 divergence impossibility (same-transaction write, fail-closed abort) | **Yes** — §3.3/§3.4 |
| T-4 completeness (V-6 sweep, zero unenumerated mutating sites) | **Yes** — §3.4 |
| T-5 actor attribution (verified caller only, never anonymous, no header) | **Yes** — §3.3 |
| I-1 IDOR (PM ICA-09 scoping, collection row-filter, fail-closed empty list) | **Yes** — §3.1 |
| I-2 deny-path disclosure (401/403/503 zero entries, existence after authorize) | **Yes** — §3.1/§3.2 |
| I-3 PII redaction (TM-1 list verbatim, both sides, any depth, addresses visible) | **Yes** — §3.3 |
| I-4 secret guard (redact → guard → INSERT, abort whole transaction, no outbox) | **Yes** — §3.3 |
| D-1/D-2 (bounded query, limit cap, one extra INSERT) | **Yes** — §3.1 |
| E-1/E-2 (no access widening beyond the gated read; injection closed) | **Yes** — §3.5/§3.6 |
| S-1/S-2 (no fake identity, no unauthenticated history) | **Yes** — §3.2/§3.3/§3.6 |
| V-1…V-6 build-verification items | **Yes** — V-1/V-2/V-3/V-5/T-5/I-1 verified in code + the security suite; V-4 deferred to the agent track (recorded); V-6 sweep clean post-TEST-AUD-1 |
| V-7 (m-1557 outcome — gated model stands) | **Yes** — the `viewProductOrderData` gate is delivered and load-bearing; no auth-only weakening landed |

## 5. Minor observations (no fix required)

1. **405 refusal runs without handler-level auth** (by design, documented in the router docstring): the gateway Cognito authorizer covers the ANY-method route at deploy, so unauthenticated writes are refused 401 at the gateway; the handler-side 405 is the second line for authenticated callers and discloses nothing (static message). No action.
2. **PM collection row-filter caps at 10000 entity ids per table** (`audit_entity_ids_under_projects`): at showcase volumes this is unreachable; if ever exceeded it **under**-discloses (fail closed), never over-discloses. No action.
3. **Fallout-action audit context carries `failureReason`/`comment`** (free-text, mirrors the existing fallout-task fields): free-text PII under unlisted key names is the accepted residual R-5; change #9's data-driven classifier is the designed fix. No action this change.
4. **Residuals R-1…R-6 from the threat model stand unchanged** (no DB-level immutability; reject-entry crash-window duplicate; PM 404/403 existence oracle on unguessable uuids; fail-closed secret guard blocking a legitimate write; free-text PII under unlisted names; unbounded append-only growth). All accepted, tracked.

## 6. Pending (noted, not failed)

- **Group 7 infra** (IAM grants, the `viewProductOrderData` Cedar policy + role permit, config): held behind the migration-CR fix, not yet built. The follow-up infra review must confirm least-privilege (orderOperations + integrationEngineer only, no M2M grant), `cdk-nag` cleanliness, and the deploy-gated real-Cedar legs. The read gate fails closed until the permit lands (§3.5) — no security regression from the pending infra.
- **V-4** (MCP tool token inheritance through AgentCore Gateway): deferred to the agent track (roadmap #10/#13) — forward obligation, recorded in the test-report §10.
- **Dev-leg integration tests + task 10.2 smoke:** deploy-gated (run after group 7 / group 10 land).

## 7. Verdict

**PASS** — no blocker, no major. Every threat-model mitigation required at build time is verified in the delivered code; the two test-stage defects are fixed and regression-pinned; the TEST-AUD-1 severity is confirmed (major, resolved); dependency audits and the secret grep are clean. The pending group-7 infra legs are noted for the follow-up infra review and do not fail this review (the gate fails closed without them).
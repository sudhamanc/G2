# Security review: add-user-groups

- **Change:** `add-user-groups`
- **Stage:** `review-security` (mode `code`) — round 2, re-review after the F-1 fix
- **Author:** `security-reviewer`
- **Date:** 2026-12-31
- **Verdict:** **PASS** — F-1 (major) verified fixed in `services/party-account/src/party_account/reads.py` and in an independent transient-failure probe; the two remaining findings are minor advisories (F-2, F-3), non-blocking and recorded for follow-up.
- **Implementation digest:** `2401dbe12d7925a9136a71dd2383b5c233395b37b9239484e32d3b810aa2376a` (matched before and after this review; supersedes the round-1 digest `b3a9906bdccb30bb5d7c36511d7733fbee980777b18083bc19dadeced64bd065`)
- **Test run receipt:** `496b7a7f-cf08-4155-948f-99bc989d9f36:1` (round-1 receipt `d74cc033-a5b4-44ff-8a6b-0af75ac9e50b:1`)
- **Inputs:** `factory/threat-model.md`, `factory/test-report.md` (updated receipt), `factory/review-security.md` (round 1), `factory/review-code.md`, `design.md`, `proposal.md`, `specs/{identity-access,party-account,studio}/spec.md`, `contracts/openapi/{identity-access,party-account}.yaml`, ADR-0051, ADR-0052, ADR-0024, `AGENTS.md` §8.6, the full `git diff` and the new files.
- **Board:** `m-5169` (F-1, major, `backend-developer`) verified and closed by `security-reviewer` after the fix (verification reply `m-5193`); `m-5170`, `m-5171` (F-2, F-3, minor advisory) remain open as non-actionable records.

---

## 1. Round-2 scope

Between round 1 (verdict `CHANGES_REQUESTED`, finding F-1) and this round, the only changed files are:

- `services/party-account/src/party_account/reads.py` (F-1 fix),
- `services/party-account/tests/test_reads.py` (F-1 regression test),
- the factory records (`test-report.md`, `review-code.md`, this file).

Verified by file modification times against the round-1 review and by the diff of the whole change: every other product, test, infra, contract and UI file is identical to what round 1 reviewed, so the round-1 control verification (§3) still stands for all of it; the party-account collection handlers were re-read in full and re-tested as below.

---

## 2. Findings

### F-1 — MAJOR — RESOLVED — `services/party-account/src/party_account/reads.py` — collection row filter fails open on a transient coverage-read failure (owner: `backend-developer`)

**What was wrong (round 1).** `list_customers` / `list_party_roles` / `list_accounts` caught a coverage-read failure and set `scope = None`, conflating "row filter not applicable (admin/M2M)" with "coverage read failed". If the first read failed transiently and `authorize()`'s repeat read succeeded, the request was allowed and the repository ran with `row_filter=None` — every customer's rows to a non-admin PM/programManager.

**Fix now in the code (verified).** `_collection_row_filter()` is removed and replaced by `_collection_scope() -> (applies, scope)`:

- `applies = row_filter_applies()` is separate from `scope`; `scope` is `None` only when `applies` is `False` (admin / M2M client).
- For a non-admin user, `customer_scope()` is resolved once; any exception is mapped to `_fail_closed(exc)` — one `request.unavailable` / `failed` `identity_audit_entry` row (actor = verified caller, target `PartyCollection`) and a TMF 503 `PolicyServiceUnavailable`; an audit-write failure raises the contained 500 while the request stays denied (TM-05). `authorize()` is never reached on failure.
- All three list handlers (lines 404–408, 464–468, 520–524) do: `applies, scope = _collection_scope()`; `_authorize_collection(directory_scope=scope)`; `if applies and scope is None: raise _fail_closed()` (defensive); `assigned = scope[0] if applies and scope is not None else None`. `repository.list_*` receives `row_filter=None` only when `applies` is `False`.
- Admin and M2M paths are byte-identical to the delivered decision (`(False, None)` → `authorize` with no directory scope).
- Imports are complete (`write_audit_entry` from `galaxy_common.audit`, `_logger`, `_READ_ACTION`, `_PARTY_COLLECTION`); no reference to the removed helper remains in `reads.py`.

**Independent evidence (this review, not only the shipped test).**

- Re-ran the round-1 probe with a one-shot failure on the first `customer_scope()` call (subsequent reads succeed), caller `user-pm2` (covered only for `customer-b` via group `g-1`):
  - healthy: `customers 200 ['customer-b']`, `partyRoles 200 ['r-b']`, `accounts 200 ['ba-b']`;
  - transient first-read failure, for all three collections: `503 PolicyServiceUnavailable`, `vp_calls=0`, `customer-a in body=False`, audit rows `[('request.unavailable','failed','PartyCollection','user-pm2')]` (exactly one).
- The shipped regression test `services/party-account/tests/test_reads.py::test_transient_collection_coverage_failure_fails_closed_503_with_audit` loops over all three handlers with a one-shot `identity_user_group_member` failure and asserts 503 `PolicyServiceUnavailable`, no `FROM party_customer/party_role/party_account` SQL, no item names, no `x-total-count`/`x-result-count` headers, `vp.calls == []`, and exactly one `request.unavailable` / `failed` audit row with actor `user-pm2` and target `PartyCollection`. It passed in the fresh run below.

**Recheck after fix.** `services/party-account` 188 passed (187 before + the new regression); `tests/security/test_party_account_security.py` with `cedarpy` 29 passed; contract `test_party_account_contract.py` + `test_user_groups.py` 84 passed; integration `test_user_groups.py` 8 passed; `identity-access` 294, `py-common` 714, `tests/repo` 9, `infra` 823 passed. Thread `m-5169` verified and closed (`m-5193`).

### F-2 — MINOR (advisory, non-blocking) — `services/identity-access/src/identity_access/group_members.py` — malformed member id returns 404 before any Cedar decision (owner: `backend-developer`)

`delete_user_group_member` calls `uuid_or_404(path_id(...))` before `_authorize_group`, so `DELETE /userGroupMember/not-a-uuid` returns 404 to any authenticated caller with no Cedar decision and no `request.denied` audit row. No data is exposed and the answer is uniform for malformed ids (not an existence oracle); recorded, not required for PASS. Board `m-5170`.

### F-3 — MINOR (advisory, non-blocking) — `services/identity-access/src/identity_access/demo.py:197-225` — transient coverage-read failure yields an unaudited contained 500 (owner: `backend-developer`)

If the first `_caller_scope()` fails transiently and `authorize`'s repeat succeeds, the row filter is re-read (`_caller_scope()[0]`); a third-read failure propagates as a contained 500. The row filter still applies or no rows are returned, so no data leaks; the outcome is an unaudited 500 rather than the design's audited 503. Recorded, not required for PASS. Board `m-5171`.

---

## 3. Threat-model control verification

Every control in `factory/threat-model.md` §9. The party-account collection fail-closed row is now **verified**; all other rows were verified in round 1 against the unchanged code and re-confirmed by the fresh suite runs in round 2.

| Control | Verified | Evidence |
|---|---|---|
| New Cedar actions/entities/policies exact; counts; additive only; no Client grant | Yes | `infra/lib/identity-stack.ts`: five additive statements (`manageGroupMembership`, `readUserGroup` collection/item, `searchDirectoryUsers`, `readUserGroupAuthority`), all `principal is User`; `manageUserGroup` has no permit (admin via unchanged `adminFullAccess`); delivered policies untouched; `infra/test/identity-stack.test.ts` asserts exact statements/counts (infra 823 passed). |
| Cedar decision before load, no existence oracle | Yes (F-2 advisory) | `groups.py` `get_user_group`/`list_user_group`/`create`/`patch`/`delete` decide first; `group_members.create` extracts the body group id before validation; `delete_user_group_member` derives `targetGroup` from the row (no data returned) and gives 403 for unknown/other, admin 404. `tests/security/test_user_groups.py::test_no_existence_oracle_for_group_admin_admin_gets_404`, `test_group_admin_allowed_only_own_group_read_and_membership`. |
| Reserved context keys (`administeredGroups`, `targetGroup`) | Yes | `policy.py` `_RESERVED_CONTEXT_KEYS`; `extra_context` carrying them raises `ValueError` before any VP call/audit; `administeredGroups` present even when empty for opted-in user callers; handlers pass `group_authority_scope` from one `resolve_scope`. `test_reserved_context_keys_rejected_before_any_vp_call_or_audit`, `test_policy.py`. |
| Fail closed (VP 503, deny 403, directory 503, audit failure 500 contained) | **Yes** (F-1 fixed) | `policy.py`, `group_auth._fail_closed`, `group_authority`, `portal-events-authorizer` and, after the fix, party-account collection handlers (`reads._collection_scope` / `_fail_closed`) all fail closed; the transient-failure probe returns 503 with no rows and one `request.unavailable` audit row for all three collections. |
| Effective coverage (direct ∪ group; PGM union) and next-request revocation | Yes | `galaxy_common/directory.py` `_EFFECTIVE_COVERAGE_QUERY` (UNION ALL), `resolve_scope`, `customer_scope`, `covers_customer`; consumers: party-account `reads.py`/`resolution.py`, identity-access `demo.py`, `portal-events-authorizer`; project-management/product-ordering/service-ordering inherit via `authorize` with no product-code change. Integration and py-common `test_directory.py` suites pass. |
| Authn on every entry point; M2M 403; delivered admin resources stay admin-only | Yes | all new handlers are `tmf_handler(..., auth=auth_config())`; routes added in `identity-access-stack.ts` (routes only); router dispatches `userGroup`, `userGroupMember`, `userGroupAuthority`, `user`; every new permit is `principal is User`; `manageIdentity`/`readAudit` unchanged. `test_m2m_client_is_403_on_every_new_route_and_probe`, `test_group_admin_authority_never_opens_delivered_admin_resources` (28 passed for user-groups + AppSync security). |
| Input handling / injection / mass assignment | Yes | fixed parameterized SQL literals (`groups.py`, `group_members.py`, `users.py`, `reads.py`); no f-strings/concatenation (`tests/repo` 9 passed); `lower(email) LIKE %s ESCAPE '\'` with `escape_like`; UUID parse; Pydantic closed models (`extra="forbid"` create/member; merge-patch ignores unknown members; `null` 400; `administrators: []` 409); 200-reference bound via `max_length`; name 1–200; search 1–100 + status enum; no `eval`/`exec`/template. |
| Idempotency | Yes | `require_idempotency_key` on POST/PATCH/DELETE; GET/HEAD/OPTIONS never wrapped; effective key `{handler}#{principal}#{sha256(key)}`; failed key reusable; replay returns stored response. `test_idempotency_replay_and_cross_principal_independence`, `test_failed_command_key_is_reusable_after_503`. |
| Audit in the same transaction; action strings; no PII; denied audit | Yes | allow-path writes inside the same `db.transaction` (actions `userGroup.create/rename/admins.update/members.update/customers.update/delete`, `userGroup.member.add/remove`, target = group id, actor = verified sub); Cedar denials write `request.denied`; validation/conflict 400/404/409 write none; no email in audit rows. |
| Seed least privilege / idempotent | Yes | parameterized get-or-create adds only the `customerProjectManager` role row and `galaxy-pm` membership; no new user/group/Cognito group; `galaxy-admin` not granted. Seed and integration tests pass. |
| Sync-only (no queue/DLQ/event/AsyncAPI) | Yes | `identity-access-stack.ts` diff adds routes only; no queue/topic/rule/secret/IAM change; no events produced or consumed. |
| Live channel authorizer | Yes | `portal-events-authorizer` uses shared `customer_scope`; admin pass, strict `/users/{id}/*` sub-match, strict `/projects/{uuid}`, unknown/uncovered denied, `ttlOverride: 0`, fail-closed wrapper; no token/claim/channel logged. Authorizer 39 tests, AppSync security 11 tests pass. |
| Studio: probe first; group-admin view; no unsafe HTML; no persistent token | Yes | `UsersAndGroupsScreen.tsx` gates on the uncached `useUserGroupAuthority` probe; no group/user request before it; refusal renders `AccessRefused` with reason + correlation id; `GroupAdminView` calls only `useUserGroups`; React text nodes only (no `dangerouslySetInnerHTML`/`innerHTML`); tokens in memory only. Studio 338 tests pass (round 1; Studio unchanged). |
| Party-account additive programManager permits (final set 9) | Yes | `party-account-stack.ts` adds `partyReadCollectionProgramManager` and `partyReadAssignedRecordProgramManager` (same shape as delivered PM permits, `principal is User`, `resource is PartyCollection` / `PartyRecord` + `context.assignedCustomers.contains(context.targetCustomer)`); seven delivered statements byte-identical; stack test asserts 9 policies and exact text; `cedarpy` tests pass (29). |
| Secrets / PII / logs | Yes | no secret literal in changed production code; logs carry method/path/action/target/correlation only (test asserts search term/email/payload absent from caplog); API access-log config and CloudFront logging unchanged; `assert_no_secrets` on idempotency/audit paths. |
| `cdk synth` / cdk-nag | Yes | round-1 synth from `infra/` with `AwsSolutionsChecks` registered completed with `Successfully synthesized` and no nag failure; infra suite re-run after the fix (823 passed, includes Lambda bundling of `reads.py`). |
| Migrations 0015–0021 | Yes | static DDL, typed columns, unique constraints, FKs, `CREATE INDEX ASYNC`, no `jsonb`; migrations tests pass; bundle parity. |

---

## 4. Accepted residual risks (threat model §7) — re-confirmed

| ID | Confirmed in implementation |
|---|---|
| R-1 | Group-admin self-add / any-user add permitted and audited (`userGroup.member.add`, actor sub, target group id); admin sees roster + audit and can remove the member or covered customer. Owner-accepted (ADR-0051). |
| R-2 | Policies use `.isEmpty()`/`containsAny`; validation OFF; statement/count assertions and `cedarpy` tests in place; dev smoke of the five permits remains a deploy-stage check. |
| R-3 | Admin authority rides the Cognito `cognito:groups` claim (delivered, unchanged); group-admin authority is data read at decision time. |
| R-4 | Audit append-only by convention; shared DSQL role can update/delete rows (delivered limitation, no new write path). |
| R-5 | Membership audit target is the group id only (no member id/email); no PII in audit rows. |
| R-6 | Search term can appear in WAF sampled requests only; API access logs and structured logs exclude the query string; CloudFront logs disabled. |
| R-7 | Runtime router Lambda keeps the delivered `dsql:DbConnectAdmin`; no handler builds DDL/SQL dynamically. |
| R-8 | Live subscriptions re-decided on connect/subscribe (`ttlOverride: 0`), not per event. |
| R-9 | Idempotency replay returns the same principal's stored response for 24 h without a fresh Cedar decision; no new write/data. |
| R-10 | No per-group member cap beyond NFR volumes and the 200-reference payload bound. |

---

## 5. Evidence of checks

### 5.1 Round-2 runs (this checkout, after the F-1 fix)

| Check | Result |
|---|---|
| Evidence digest before review | `2401dbe12d7925a9136a71dd2383b5c233395b37b9239484e32d3b810aa2376a` — matches assignment |
| Evidence digest after review | `2401dbe12d7925a9136a71dd2383b5c233395b37b9239484e32d3b810aa2376a` — matches assignment |
| `uv run --directory services/party-account pytest tests -q` | 188 passed |
| `uv run --with cedarpy pytest tests/security/test_party_account_security.py -q` | 29 passed |
| `uv run pytest tests/security/test_user_groups.py tests/security/test_pm_assignment_appsync_auth.py -q` | 28 passed (plus 1 cloud-gated skip in `test_party_account_security.py`, covered by the cedarpy run above) |
| `uv run --with schemathesis pytest tests/contract/test_party_account_contract.py tests/contract/test_user_groups.py -q` | 84 passed |
| `uv run pytest tests/integration/test_user_groups.py -q` | 8 passed |
| `uv run --directory services/identity-access pytest tests -q` | 294 passed |
| `uv run --directory packages/py-common pytest tests -q` | 714 passed |
| `uv run pytest tests/repo -q` | 9 passed |
| `npm --prefix infra test -- --runInBand` | 823 passed (36 suites) |
| `npx openspec validate add-user-groups --strict` | valid, exit 0 |
| Independent one-shot-failure probe (customers / partyRoles / accounts) | 503 `PolicyServiceUnavailable`, 0 VP calls, 0 rows, 1 `request.unavailable`/`failed` audit row (target `PartyCollection`, actor `user-pm2`) |
| Board: `m-5169` verified and closed by `security-reviewer` | done (`m-5193`) |

### 5.2 Round-1 runs still standing (unchanged code)

| Check | Result |
|---|---|
| Digest round 1 | `b3a9906bdccb30bb5d7c36511d7733fbee980777b18083bc19dadeced64bd065` (matched) |
| Security suites (user-groups + party + AppSync) | 56 passed, 1 skipped |
| `services/identity-access`, `packages/py-common` | 294 / 714 passed |
| Contract `test_user_groups.py` (+ schemathesis) | 20 passed |
| `portal-events-authorizer`, `infra/lambda/seed` | 39 / 15 passed |
| `apps/studio` Vitest | 338 passed |
| `cdk synth` from `infra/` (`AwsSolutionsChecks` registered) | exit 0, no nag findings |
| `npm audit --omit=dev` | 0 vulnerabilities |
| `uv export ... \| uvx pip-audit -r /dev/stdin` | No known vulnerabilities found |
| `git grep` secret-literal scan on changed sources | no secret/credential literal in production code |
| `tests/security/test_secret_scan_gate.py` + `test_secret_inspection.py` | 15 passed, 2 skipped (cloud-gated) |
| `tests/security/secret_scan_gate.py` (live Langfuse trace scan) | **SKIP — exit 2, `LoginRefreshRequired`** (AWS/Langfuse session expired) |

### 5.3 The secret-scan gate gap (still relevant, not blocking)

`tests/security/secret_scan_gate.py` requires the `galaxy/langfuse` secret and an AWS session; credentials are still expired in this checkout, so it exits 2 and scans nothing. It is not a blocker for PASS: the gate scans Langfuse trace payloads produced by the agent-tracing halves, and this change adds no agent, MCP tool, model profile, tracing hook, prompt, stream, queue, outbound call or secret. The repository secret-scan tests pass (15 passed, 2 cloud-gated skips) and the review's literal scan and file review found no secret in the changed code. Recorded as a deploy-stage verification to re-run once credentials are restored (the deploy stage owns the dev smoke).

---

## 6. Verdict

**PASS.** F-1 is fixed in the code and proven by an independent transient-failure probe and the new regression test (all three collections fail closed with 503 `PolicyServiceUnavailable`, no rows, one `request.unavailable` audit row, no VP call). No blocker or major finding remains. F-2 and F-3 are minor advisory items recorded on the board for follow-up and do not block PASS. The accepted residual risks R-1–R10 stand, with R-1 (group-admin self-add, audited, admin-revocable) the substantive owner-accepted risk; the secret-scan gate remains a recorded deploy-stage verification gap due to the expired AWS session.

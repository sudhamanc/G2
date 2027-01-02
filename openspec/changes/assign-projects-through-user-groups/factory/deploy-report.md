# Deploy report: `assign-projects-through-user-groups`

- **Stage:** deploy — task 13.1 (operator release gate) **PASS**, and task 13.2
  (post-release dev verification) **PASS**. The first 13.2 pass was
  CHANGES_REQUESTED on two smoke-script expectation defects (D-SMOKE-1,
  D-SMOKE-2); both were fixed in `scripts/smoke_assign_through_groups.py` at
  commit `30cb56bf` and the live smoke was re-run once: **exit 0, 30 legs PASS,
  0 FAIL, `smoke checks PASS`**. The pre-fix run (26 PASS / 4 FAIL, exit 1) is
  retained in §7.5 for audit.
- **Target:** `dev` — profile `aws-toolkit`, region `us-east-2`, account
  `203407759531`.
- **Checkout:** `change/assign-projects-through-user-groups`; dev runs against
  the release at `a06da478` (merge commit `87695195` brought `origin/main`
  `c4c716df` in, docs-only; post-merge Stage 9 rerun `testRun 240ab21f:1` and
  both reviews repeated PASS, digest `bba2b8b2`, `validationRun 0d1e1b97:1`).
  Closing run at HEAD `30cb56bf` (only the D-SMOKE smoke-script alignment since
  `a06da478`; Stage 9 rerun `testRun 303321bc:1`, both reviews PASS, digest
  `aeee478d`, `validationRun 0d1e1b97:1`; evidence check green).
  `origin/main` is `c4c716df`, branch 0 behind / 17 ahead.
- **Verdict:** **PASS for 13.1 and 13.2** — `node scripts/release.mjs apply
  --target=dev` exited **0** on attempt 2 (run `05f06b48`); 30 stacks released
  (392 changes applied), the shared smoke test passed, final line
  `Released a06da478 to dev. Smoke test passed.` All 13.2 live checks passed:
  real Verified Permissions 34/34 with `.isEmpty()` accepted, DSQL `CHECK`s
  validated and `DROP INDEX` applied, deletion guard 409/204, hosted Portal live
  channel and hosted e2e 12/12, `GALAXY_POLICY_FORCE_FAIL` absent, post-fix live
  smoke 30 PASS exit 0.
- **Recorded at:** 2027-01-01 (13.1 and first 13.2 run); closing update after the
  D-SMOKE-1/D-SMOKE-2 fix and the post-fix live smoke at `30cb56bf`
- No secret value was read or recorded; only identifiers, counts, URLs, counts
  and the printed messages appear below.

## 1. Preflight (not deployment)

| Check | Command | Result |
|---|---|---|
| Synth (cdk-nag) | `npm --prefix infra run synth` | **PASS (exit 0)** — `Successfully synthesized to …/infra/cdk.out`, 31 stacks; zero cdk-nag findings and no new suppression. Only the two acknowledged `INFO` annotations (`Annotation::aws-lambda:Function.DurableConfig` on `Galaxy-dev-Orchestration/PlanItemFunction` and `Annotation::aws-cdk-lib.aws-bedrockagentcore:containerUriValidationSkipped` on `Galaxy-dev-AgentRuntime`). |
| Project-management bundle parity | `uv run --directory infra/lambda/project-management-migrations pytest tests -q` | **PASS** — 17 passed (pins `0160`–`0169`, byte-identical to the service migrations). |
| Identity bundle parity | `uv run --directory infra/lambda/migrations pytest tests -q` | **PASS** — 13 passed (pins `0022`, byte-identical to the service migration). |
| Branch position | `git rev-list --count HEAD..origin/main` | **PASS** — 0 behind, so the release safety check accepts the tree. |
| Docker | `docker info --format '{{.ServerVersion}}'` | **PASS** — engine running (29.10.2), agent runtime image built and pushed. |

## 2. Release runs

The only deployment command form used: `node scripts/release.mjs apply --target=dev`,
run from the checkout root, **once per attempt**, with no pipes and no redirects.

### Attempt 1 — run `30462c7c`, exit 3 (safety stop, dev untouched)

- **Command:** `node scripts/release.mjs apply --target=dev`
- **Exit code:** `3`
- **Printed output (verbatim):**

```text
STOPPED
This branch is behind origin/main. Merge main first, or the release undoes merged work.

Exit code: 3
```

- **What happened:** the safety check stopped the release before any stack was
  deployed; no change set was created and no AWS resource was touched.
- **Cause:** `HEAD` was `c0d9b692`; `origin/main` had moved to `c4c716df`
  (`docs(roadmap): reserve ADR 0057 for per-agent tool configuration`), 1 commit
  ahead, docs-only.
- **Resolution:** `origin/main` was merged into the branch (merge commit
  `87695195`, docs-only), Stage 9 was re-run and both reviews repeated PASS, the
  evidence check was green at `a06da478`, and the release was attempted once
  more.

### Attempt 2 — run `05f06b48`, exit 0 (released and smoke-tested)

- **Command:** `node scripts/release.mjs apply --target=dev` (no pipe, no redirect)
- **Exit code:** `0`
- **Final line:** `Released a06da478 to dev. Smoke test passed.`
- **Stacks to release (30):** `Galaxy-dev-Baseline`, `Galaxy-dev-Identity`,
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-IdentityAccess`,
  `Galaxy-dev-EventHub`, `Galaxy-dev-IntegrationHub`, `Galaxy-dev-ProductCatalog`,
  `Galaxy-dev-ServiceCatalog`, `Galaxy-dev-CpqSimulator`,
  `Galaxy-dev-OrderIntakeStub`, `Galaxy-dev-InventorySync`,
  `Galaxy-dev-ProductOrdering`, `Galaxy-dev-ServiceOrdering`,
  `Galaxy-dev-PartySimulator`, `Galaxy-dev-PartyAccount`,
  `Galaxy-dev-ProjectManagement`, `Galaxy-dev-PortalEvents`,
  `Galaxy-dev-ModelRegistry`, `Galaxy-dev-HubSeed`, `Galaxy-dev-BillingBridge`,
  `Galaxy-dev-IntegrationHubStub`, `Galaxy-dev-InventorySimulator`,
  `Galaxy-dev-NrmSimulator`, `Galaxy-dev-Orchestration`,
  `Galaxy-dev-EmailCaptureSimulator`, `Galaxy-dev-Notifications`,
  `Galaxy-dev-CosmosSimulator`, `Galaxy-dev-OsoSimulator`,
  `Galaxy-dev-WebHosting`, `Galaxy-dev-AgentRuntime`.
- **Stacks updated (all 30 applied changes, 392 changes total), in the order the
  release deployed them:** `Baseline` 3, `Identity` 17, `ComponentIdentities` 17,
  `InventorySimulator` 3, `NrmSimulator` 3, `PartySimulator` 7,
  `EmailCaptureSimulator` 3, `CosmosSimulator` 10, `OsoSimulator` 10,
  `CpqSimulator` 8, `EventHub` 23, `IdentityAccess` 36, `OrderIntakeStub` 4,
  `PartyAccount` 11, `IntegrationHub` 21, `ProductCatalog` 18,
  `ModelRegistry` 7, `IntegrationHubStub` 5, `ServiceCatalog` 18,
  `InventorySync` 12, `BillingBridge` 15, `HubSeed` 4, `ProductOrdering` 16,
  `ServiceOrdering` 12, `ProjectManagement` 30, `PortalEvents` 12,
  `Notifications` 23, `Orchestration` 28, `WebHosting` 10, `AgentRuntime` 6.
  (Every stack in the plan was updated; none reported "nothing to change".)
- **Change-relevant stacks and what they carried:**
  - `Galaxy-dev-Identity` (deployed 2nd, 17 changes) — Cedar reference schema
    additions (`GroupQueue`, `GroupTarget`, `AssignmentTarget`,
    `readAssignmentTarget`, `appliesTo` additions; validation stays `OFF`, no
    policy count change) and the identity migration bundle including
    `0022_identity_user_display_name.sql`.
  - `Galaxy-dev-ProjectManagement` (deployed 25th, 30 changes) — migrations
    `0160`–`0169` (owner-group column, two-column `CHECK`s NOT VALID + `ALTER
    TABLE ASYNC … VALIDATE CONSTRAINT`, partial indexes, `DROP INDEX` of the
    superseded unassigned index, rule `target_group_id` / nullable
    `target_user_id`), the five additive Cedar policies (project-management
    policy count 15 → 20) and the two `has`-guards, plus the `GET /groupQueue`
    and `GET /assignmentTarget` routes on the delivered router Lambda.
  - `Galaxy-dev-IdentityAccess` (deployed 12th, 36 changes) — the single new
    `ssm:GetParameter` statement on the exact
    `/galaxy/dev/project-management/api-endpoint` ARN and the
    `GALAXY_PM_API_ENDPOINT_PARAMETER` environment variable.
  - `Galaxy-dev-WebHosting` (deployed 29th, 10 changes) — the two new props
    wired by the two `infra/bin/galaxy.ts` lines (`eventHubApiEndpoint`,
    `portalLiveChannelUrl`), the Studio `/tmf-api/event/*` forwarding behavior,
    the Studio runtime key `VITE_EVENT_HUB_API_BASE_URL: '/'`, the Portal
    runtime key `VITE_APPSYNC_EVENTS_URL` and its single `wss://<host>`
    `connect-src` entry.
  - Note on order: the runbook listed the expected order Identity →
    ProjectManagement → IdentityAccess → WebHosting; CDK's dependency order
    deployed Identity, then IdentityAccess before ProjectManagement, then
    WebHosting. All four applied their changes and the smoke test passed.
- **Outputs refreshed:** 31 stacks; `infra/cdk-outputs.dev.json` rewritten
  (`refreshed Galaxy-dev-WebHosting (3 outputs)`, `PortalEvents (4)`,
  `ProjectManagement (6)`, `IdentityAccess (2)`, `EventHub (8)`).
- **Selected outputs:**
  - Studio: `https://d3ilccxboutahx.cloudfront.net`
  - Portal: `https://d1c89ifg7dyng9.cloudfront.net`
  - Portal live channel (`EventsApiRealtimeEndpoint`):
    `wss://cdcdne52kbe4rhf6fw35ug77je.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime`
  - Event hub API: `https://aewequ8r24.execute-api.us-east-2.amazonaws.com`
  - Project-management API: `https://qxxnzyqq9c.execute-api.us-east-2.amazonaws.com`
  - Identity-access API: `https://19poan7n3k.execute-api.us-east-2.amazonaws.com`

## 3. Smoke test (the shared smoke the release runs)

The release ran the shared smoke test and reported `smoke test passed`; 29
smoke lines including:

- health endpoint → HTTP 200, status `ok`, opaque version `b20361c61aac1ccb`;
- event-hub, product-catalog and service-catalog unauthenticated calls → TMF 401
  `MissingToken`;
- Studio and Portal serve the app at a deep link, send their security headers,
  serve their script, carry their sign-in settings, pass API calls through (HTTP
  401 without a token) and match `STUDIO_ORIGIN` / `PORTAL_ORIGIN` in
  `infra/lib/web-origins.ts`;
- the `add-intake-routing-and-agreement` checks (agreement filter, simulator
  `targetUrl`, demo agreements seeded, mis-routed 12-site submission rejected
  400 with the routing rule, agreement-path submission completed, hub
  `/invoke getAgreement` returned TMF651) — `all add-intake-routing-and-agreement
  checks passed`.

The change's **own** live smoke (`scripts/smoke_assign_through_groups.py`) and
the live seed are task 13.2 and have not been run yet.

## 4. Cost and idle note

No new queue, secret, table, Lambda, distribution or hourly-charged resource is
added by this change: the hosting change is two props, one CloudFront behavior
and CSP/runtime-config text on the delivered distributions; migrations and the
five Cedar policies are additive. Idle cost stays ≈ $0; nothing in this change
has an always-on charge. The release also re-applied the pre-existing
`Galaxy-dev-AgentRuntime` stack from `origin/main` (6 changes, image rebuilt and
pushed) — that stack is not part of this change and its idle cost is unchanged.

## 5. Rollback guidance

- Redeploy the previous stack versions for `Galaxy-dev-Identity`,
  `Galaxy-dev-ProjectManagement`, `Galaxy-dev-IdentityAccess` and
  `Galaxy-dev-WebHosting` (CloudFormation rolls back automatically on a failed
  deploy).
- The additive columns (`identity_user.display_name`, owner-group columns),
  constraints, indexes and the five Cedar policies are harmless when left in
  place; reverting code does not require removing them.
- Reverting hosting restores the Portal "Live updates are not configured" banner
  (the runtime key is absent) and removes the Studio event-hub path;
  `infra/bin/galaxy.ts` is reverted in the next holder's turn.
- Dev teardown is human-only and needs a person in a terminal.

## 6. Task 13.2 — summary and routed defects

Run sequentially, one live suite at a time, after the 13.1 release exited 0;
`tests/integration/test_project_management_dev.py` was not run; no smoke leg
submitted an order.

| 13.2 item | Result |
|---|---|
| Offline self-checks (`seed_pm_assignment_and_checklists.py --self-check`, `smoke_assign_through_groups.py --self-check`) | **PASS** — `seed self-check PASS` (exit 0), `smoke self-check PASS` (exit 0); after the D-SMOKE fix the smoke self-check is 23 PASS / 0 FAIL (exit 0) on `30cb56bf` |
| Live seed once | **PASS** — exit 0, `seed complete: creates=19 by_kind={'roles': 0, 'users': 1, 'user_roles': 3, 'customer_assignments': 0, 'supervision': 0, 'templates': 0, 'rules': 0, 'groups': 2, 'group_members': 3, 'projects': 4, 'project_assignments': 2, 'project_closures': 3, 'tasks': 1} deactivated=1` (two groups, four projects, `pm-noemail`/`ops-1`/`u-9` fixtures) |
| Real Verified Permissions (`IsAuthorized` against store `BjbiNEaHgmrgYgNCMyegvf`) | **PASS** — 34/34 cases matched, every response `errors: []`; `.isEmpty()` **accepted** (fallback not needed). §7.1 |
| DSQL two-column `CHECK`s and `DROP INDEX` on the dev cluster | **PASS** — both constraints present and valid (`convalidated = true`), `idx_project_customer_project_unassigned` absent, `…_unassigned_v2` and `…_group_queue` present; no fallback needed. §7.2 |
| Deletion guard live (409 / 204 / 503) | **PASS for 409 and 204**; the malformed/non-`https://` SSM → 503 leg was **not exercised live** (supervisor instruction: do not change the live SSM parameter; covered by `tests/integration/test_assign_through_groups.py:1043-1068` and `tests/security/test_assign_through_groups.py` Part C). §7.3 |
| Hosted Portal live channel | **PASS** — smoke leg 9 passed (runtime config carries `wss://…/event/realtime`, no publishing key, page loads it; the not-configured banner is absent) and `tests/e2e/hosted-live-updates.spec.ts` ran 12/12 passed against the deployed addresses. §7.4 |
| `GALAXY_POLICY_FORCE_FAIL` | **PASS** — absent from the environment of all 147 deployed Lambda functions. |
| Live smoke (`scripts/smoke_assign_through_groups.py`) | **PASS after the D-SMOKE fix** — pre-fix run exit 1 with 26 PASS / 4 FAIL (smoke-script expectation defects D-SMOKE-1/D-SMOKE-2, kept in §7.5 for audit); post-fix run at `30cb56bf` **exit 0, 30 PASS, 0 FAIL, `smoke checks PASS`**. §7.5 |
| `tests/security/secret_scan_gate.py` (live) | **FAIL (exit 1) — known scanner findings, not this change** — 281 unaccepted hits over 52,125 project-wide observations under the same scanner-defect profile already recorded and human-accepted for `add-user-groups` (no real secret; §7.6) |

### Routed defects (both resolved — see "Resolution of the routed defects" below)

- **D-SMOKE-1 — major — owner `devops-engineer` (build fix in
  `scripts/smoke_assign_through_groups.py`).** `tmf_error_problems` defaults
  `require_message=True`, but the delivered API omits the optional `message` on
  a bare Cedar-deny 403 and on an identity-access 404 `NotFound`
  (`TmfApiError(AUTHORIZATION)` / `TmfApiError(NOT_FOUND)` carry
  `message=None`; `to_tmf_dict` excludes nulls). Affected legs: the non-covering
  member's direct project read 403 (expects `expected_message="Access denied by
  policy"`, line ~2907), the group read 404 after the deletion-guard delete
  (line ~3293) and the cleanup delete 404 (line ~2638). The in-process fake
  API returns a message for these, so `--self-check` passes while the live API
  omits it; delivered `scripts/smoke_user_groups.py` deliberately does not
  require a message, and `tests/contract/test_user_groups.py:901-902` /
  `tests/contract/test_assign_through_groups.py:551` assert status and reason
  only. Fix: `require_message=False` (drop the `expected_message` on the read
  403) for those three checks and align the fake to the live shape.
- **D-SMOKE-2 — major — owner `devops-engineer` (build fix in
  `scripts/smoke_assign_through_groups.py`).** The non-member claim refusal
  (line ~2953, and the docstring line 20-21) still expects the pre-ADV-7
  generic `Access denied by policy`; the deployed handler returns the
  documented ADV-7 wording `Caller is not a member of the user group that owns
  project '<id>'` (design.md:2070/2682, contract `forbiddenClaimNonMember`
  example `contracts/openapi/project-management.yaml:7690`, runbook
  `docs/runbooks/pm-assignment-and-checklists.md:708`, and the unit, contract,
  security and e2e suites). Fix: expect that wording and keep
  `message_excludes=(TEMP_GROUP_NAME,)` so no group name leaks.

### Resolution of the routed defects

Both findings are **RESOLVED** and closed (fix commit `30cb56bf`, only
`scripts/smoke_assign_through_groups.py` changed, 37+/12-; Stage 9 rerun and
both reviews PASS on that commit, digest `aeee478d`, `testRun 303321bc:1`):

- **D-SMOKE-1 — resolved.** `require_message=False` at the three bare-error
  checks (direct project read 403, group read 404 after the deletion-guard
  delete, cleanup delete 404; `expected_message` dropped on the read 403). The
  fake API now returns the live shape (bare 403/404 without `message`), so the
  self-check fails if the script's expectations drift back. Fix run `f3c51cf6`.
- **D-SMOKE-2 — resolved.** The non-member claim expects the documented ADV-7
  wording `Caller is not a member of the user group that owns project '<id>'`
  with `message_excludes=(TEMP_GROUP_NAME,)` kept so no group name/id leaks;
  docstring updated; the fake returns the ADV-7 wording and the
  `group_name_in_claim_refusal` negative control still fails the self-check.
  Fix run `f3c51cf6`.
- **Post-fix live smoke — PASS.** `AWS_PROFILE=aws-toolkit .venv/bin/python
  scripts/smoke_assign_through_groups.py` run once against dev `a06da478` →
  **exit 0, 30 legs PASS, 0 FAIL, `smoke checks PASS`** (§7.5). All other 13.2
  results stand.

**CR-11 closed.** The earlier sections of this report showed the pre-fix 13.2
CHANGES_REQUESTED verdict and the 26 PASS / 4 FAIL smoke; this header, the §6
table, the resolution block above and §7.5 now record the post-fix live smoke
(30 PASS, exit 0). The test-report cross-reference is aligned:
`factory/test-report.md` (Run line `30cb56bf`, digest `aeee478d`) states that
the live smoke 30 PASS exit 0 against dev `a06da478` is evidence in this
`deploy-report.md` and not re-run in the test stage — the run is recorded in
§7.5 below, so the pointer resolves. (`factory/test-report.md` is owned by
`test-engineer` and is not edited here; its historical "deploy 13.1–13.2
pending" wording at lines 645 and 884 predates this closing record and is
superseded by this report and `factory/log.md` entries 506–533.)

## 7. Task 13.2 — live evidence in detail

### 7.1 Real Verified Permissions (deployed store `BjbiNEaHgmrgYgNCMyegvf`)

Direct `verifiedpermissions:IsAuthorized` calls in the shape
`galaxy_common.policy.authorize()` sends (inline `User` principal with `roles`
and `sub`, `actionType GalaxyIdentity::Action`, bare resource types,
CedarValue `contextMap`). 34 cases, all matched the expected decision and every
response returned `errors: []`:

| Case | Decision | Determining policy |
|---|---|---|
| member claiming a group-owned row | ALLOW | `projectManagementGroupQueueClaim` |
| non-member covering PM claiming it | DENY | — |
| non-member group admin claiming it | DENY | — |
| claim call omitting `targetUserGroups` (group admin) — assignment permit not matched | DENY | — |
| group admin assign to a member | ALLOW | `projectManagementGroupQueueAssign` |
| group admin assign to a non-member | DENY | — |
| group admin assign outside their groups | DENY | — |
| plain member assign/transfer on a group-owned row (`targetUserGroups` present) | DENY | — |
| group admin on a person-owned project | DENY | — |
| member reading the named group queue | ALLOW | `projectManagementGroupQueueReadGroup` |
| member reading the group queue collection (`!isEmpty()`) | ALLOW | `projectManagementGroupQueueReadCollection` |
| group admin reading the group queue collection (`!isEmpty()`) | ALLOW | `projectManagementGroupQueueReadCollection` |
| outsider reading the named group queue | DENY | — |
| outsider reading the group queue collection | DENY | — |
| owning group's admin reading `AssignmentTarget` | ALLOW | `projectManagementReadAssignmentTarget` |
| member reading `AssignmentTarget` | DENY | — |
| PGM naming `GroupTarget` | DENY | — |
| group admin naming `GroupTarget` | DENY | — |
| PGM on a group-target rule (no `targetUserId`) | DENY | — |
| PGM in-scope person rule (`targetUserId` present) — positive control | ALLOW | `projectManagementAssignmentRuleScope` |
| omitted `targetOwner` on `ProjectRecord` — DENY, not an evaluation error | DENY | — |
| owner with `targetOwner` and coverage — positive control | ALLOW | `projectManagementManageAssignmentRecord` |
| admin on `manageProjectAssignment` `GroupTarget` / `GroupQueue`, `readProjectData` `GroupQueue`, `readAssignmentTarget` `AssignmentTarget` | ALLOW ×4 | `adminFullAccess` |
| `internalReadOnly` on every mutation (`ProjectRecord`, `UnassignedQueue`, `GroupQueue`, `GroupTarget`, `ProjectAssignmentRule`, `manageProjectData`) and on the group queue / `AssignmentTarget` | DENY ×8 | — |

- **`.isEmpty()` result:** **accepted** — the collection permit
  `ProjectManagementGroupQueueReadCollection` (policy id
  `DEiQRLYiouhRZFG4tJMXGz`) decided ALLOW with `errors: []`; the recorded
  `containsAny` fallback is **not needed** and nothing is routed to
  `backend-developer`.
- **Policies in the store:** the five new permits are present by name
  (`name/projectManagementGroupQueueAssign`, `…Claim`, `…ReadGroup`,
  `…ReadCollection`, `name/projectManagementReadAssignmentTarget`); total
  policies in the shared store 94.

### 7.2 DSQL on the dev cluster (`25ui3v6nlfd2mtvpbwljdyjvfa.dsql…`, read-only)

- `pg_constraint` → `ck_project_assignment_rule_one_target` (`convalidated =
  true`) and `ck_project_customer_project_one_owner` (`convalidated = true`) —
  both two-column `CHECK`s applied and validated; the recorded conditional-
  `UPDATE` fallback is not needed.
- `pg_indexes` on `project_customer_project` → `idx_project_customer_project_group_queue`,
  `idx_project_customer_project_unassigned_v2`, `project_customer_project_customer_idx`,
  `project_customer_project_pkey`, `uq_project_customer_project_orderfeed`;
  **`idx_project_customer_project_unassigned` is absent** — the `0165`
  `DROP INDEX` applied and the `_v2` index is the unassigned one; no fallback.
- `information_schema.columns` → `identity_user.display_name` (`text`,
  nullable), `project_customer_project.owner_group_id`,
  `project_assignment_rule.target_group_id` and `target_user_id` all present.

### 7.3 Deletion guard against the deployed stack

- **409 (live, smoke leg 5 PASS):** `DELETE /userGroup/{id}` of the group owning
  the smoke project returned `409 GroupOwnsProjects` naming the project; the
  group and the project stayed intact.
- **204 (live, smoke leg 8 PASS for the delete):** after reassignment the
  delete returned 204 and the group read returned 404; the leg's only failure
  was the optional `message` on that 404 (D-SMOKE-1). The temporary smoke group
  is deleted (cleanup 404); the smoke project stays assigned to `pm-2` as
  documented.
- **Malformed / non-`https://` SSM → 503:** **not exercised live** — the live
  SSM parameter must not be changed to test it (supervisor instruction). Read
  at 03:30Z by the supervising session (recorded, not read here): SSM
  `/galaxy/dev/project-management/api-endpoint` =
  `https://qxxnzyqq9c.execute-api.us-east-2.amazonaws.com` (String, `https`);
  identity-access role `Galaxy-dev-IdentityAccess-IdentityAccessFunctionExe-IBuJ0iZfebeP`
  holds only `ssm:GetParameter` on exactly
  `parameter/galaxy/dev/project-management/api-endpoint` plus
  `AWSLambdaBasicExecutionRole`. The 503 path is covered offline by
  `tests/integration/test_assign_through_groups.py:1043-1068` and
  `tests/security/test_assign_through_groups.py` Part C.
- Deployed env confirmed: `Galaxy-dev-IdentityAccess-IdentityAccessFunction32-…`
  carries `GALAXY_PM_API_ENDPOINT_PARAMETER=/galaxy/dev/project-management/api-endpoint`
  and `GALAXY_VP_POLICY_STORE_ID=BjbiNEaHgmrgYgNCMyegvf`;
  `GALAXY_POLICY_FORCE_FAIL` is absent from all 147 deployed Lambda functions.

### 7.4 Hosted Portal live channel

- Smoke leg 9 **PASS**: the deployed Portal's `/runtime-config.js` carries
  `VITE_APPSYNC_EVENTS_URL` as `wss://<host>/event/realtime`, carries no
  publishing key, and the page loads `/runtime-config.js` — the "Live updates
  are not configured" banner branch is not taken.
- `GALAXY_PORTAL_BASE_URL=https://d1c89ifg7dyng9.cloudfront.net GALAXY_STUDIO_BASE_URL=https://d3ilccxboutahx.cloudfront.net npx playwright test tests/e2e/hosted-live-updates.spec.ts --reporter=line`
  → **12 passed (33.5 s)**, exit 0: live indicator instead of the banner,
  backend change without reload, claimant's My follow-ups live, owner change
  live, third-party viewer fallback, no publishing key in config or code,
  deployment without channel keeps banner, Studio event-hub own-origin config,
  dead-letter and redrive answered by the event hub on the Studio address,
  unsigned 401 and other-origin refusal.

### 7.5 Live smoke — pre-fix run 26 PASS / 4 FAIL (exit 1, kept for audit), post-fix run 30 PASS / 0 FAIL (exit 0)

#### Pre-fix run (D-SMOKE-1 / D-SMOKE-2, retained for audit)

All 26 other legs **PASS**, including: setup (temporary group with `pm-1`
admin, `pm-2` and `pm-noemail` members, `customer-b`; manual project in
`customer-a`), admin group assignment → 200 with `ownerGroupId`/`ownerGroupName`,
project leaves the shared unassigned queue and appears in `GET /groupQueue` with
the group's name, member (`pm-2`) reads the group queue, non-member (`ops-1`)
`GET /groupQueue` 403 TMF Error with no count headers, member-not-covering
claim → 400 naming the customer, group admin naming a non-member → 403,
non-admin naming a group target → 403, refusals change no owner, deletion guard
409 naming the project, eligible-target person list offers only eligible
`pm-2`, `search` escapes `%` and `_` literally and never matches a labelled
identifier, group list admin-only and shows the temporary group, group-admin
assignment → 200 and `pm-2` sees the project in `GET /myFollowUps`, hosted
Portal live-channel leg, static guards (no deploy/destroy, no shell, no
concurrency import, no order submission).

The four failing legs and their observed output:

1. `group queue: a member who does not cover the customer reads the queue entry
   but the direct project read is 403 …` — `message missing` (the 403 body has
   `code/reason/status` and no `message`; smoke expected
   `Access denied by policy`). **D-SMOKE-1.**
2. `refusal: a non-member claim of a group-owned project is 403 with the generic
   message naming no group (ADV-1)` — `message="Caller is not a member of the
   user group that owns project '21514f72-…'" expected='Access denied by
   policy'`. **D-SMOKE-2.**
3. `deletion guard: after reassignment the group owns no project and DELETE
   returns 204, then the group read is 404` — `message missing` on the 404.
   **D-SMOKE-1.**
4. `cleanup: the temporary group is deleted (no smoke group left behind)` —
   `cleanup delete returned 404 malformed: message missing`. **D-SMOKE-1.**

Root cause: `scripts/smoke_assign_through_groups.py` was written in task 7.2
(commit `66beb754`) and never updated after the ADV-7 claim wording was adopted
and never live-run before 13.2; its in-process fake API returns a `message`
for the denied read/404 responses, so `--self-check` passed while the deployed
services (whose TMF errors omit the optional `message` on a bare Cedar deny and
on `NotFound`) produced no `message`.

#### Post-fix run — exit 0, 30 PASS, 0 FAIL (closes D-SMOKE-1 / D-SMOKE-2)

Run once, sequentially, after the fix commit `30cb56bf` (self-check red with the
fake in live shape → green after the expectation fix: 23 PASS / 0 FAIL, exit 0;
`ruff check` and `ruff format --check` clean):

- **Command:** `AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_assign_through_groups.py`
- **Exit code:** `0`
- **Result:** `30 PASS`, `0 FAIL`, final line `smoke checks PASS`.
- **All four previously failing legs now PASS:** the non-covering member's
  direct project read 403 (TMF Error asserted for status, keys, code, reason,
  correlation echo and no count headers, with the optional message not
  required), the non-member claim 403 naming the failing condition with no
  group name or id, the group read 404 after the deletion-guard delete, and the
  cleanup delete 404.
- **All 26 other legs PASS** as in the pre-fix run: setup, admin group
  assignment → 200 with owner group name and the project in `GET /groupQueue`,
  member queue read, non-member queue 403, the 403/400 refusals with no owner
  change, deletion guard 409 naming the project, eligible-target list (only
  `pm-2`, escaped `search`, admin-only group list), group-admin assignment →
  200 and `pm-2` sees the project in `GET /myFollowUps`, post-reassignment
  DELETE 204 then 404, hosted Portal runtime config with `wss://<host>/event/realtime`
  and no publishing key (banner absent), cleanup deleted the temporary group,
  static guards (no deploy/destroy, no shell, no concurrency import, no order
  submission).
- No order was submitted; dev state left as documented (temporary group
  deleted, smoke project assigned to `pm-2`).

### 7.6 `secret_scan_gate.py` (live, project-wide)

`AWS_PROFILE=aws-toolkit uv run --package galaxy-agent-tracing python
tests/security/secret_scan_gate.py` → **exit 1**: `observations scanned: 52125`,
`281 UNACCEPTED HIT(S)`. Breakdown: 277 `mask-pattern:bare-secret-token` hits
on non-secret text (commit SHAs, workspace paths, generated CDK resource names,
IAM policy names) and 4 `known-secret:fixture-aws-key` hits in factory
observations that quote the masking test suites' fixture keys. This is the
project-wide scanner-defect profile already recorded and human-accepted for
`add-user-groups` (FAILED WITH ACCEPTED FINDINGS; no real secret; nothing from
this change — this change adds no tracing or secrets). Not a defect of this
change; the scanner fixes remain separate. The deploy report does not claim a
clean live secret scan.

# Deploy report: add-user-groups

Status: **PASS** — release exit 0, fixed live smoke exit 0, all live verification checks passed. Tasks 10.1 and 10.2 are complete.

Run: `ce63f17a-38bd-4d21-8d15-ec338f1e9268` · attempt 1 · 2027-01-01
Checkout: branch `change/add-user-groups` · commit `44e9bafb` · worktree `add-user-groups`
Evidence check: digest `52b0a6df723ce30fc4f036ce6eb325912eb7028dfe085630475c2d11bb0c622a`, testRun `9d9619ec-1242-4686-85ff-16341ea2eba0:1` (passed; did not require a release).

## Secret-scan gate — FAILED WITH ACCEPTED FINDINGS (human decision)

The live scan was **not** rerun for this change. Per the project owner's decision the result is recorded as **FAILED WITH ACCEPTED FINDINGS**, not clean:

- The full scan was completed outside this session with the gate's `--trace-file` mode on all 13,955 Langfuse observations (2026-12-11 to 2026-12-29).
- It exited **1** (at least one unaccepted hit reported by the scanner), so the raw result is FAILED.
- Findings accepted by the human:
  - 1,761 keyword-secret-value matches are text already masked as `[REDACTED]`;
  - 71 bare-secret-token matches are commit ids, paths, tracked or public text, and generated CDK resource names;
  - 2 matches are the fixture AWS keys from the repository's own tests.
- No real secret was found, and no observation comes from this change.
- The scanner defects (re-matching masked text and exceeding the Langfuse request limit) will be fixed separately; the scanner was not changed in this change.
- This decision covers the secret scan only; every other gate stands.

## Dependency cause and restore

- **Cause (confirmed):** `npm install --no-save --no-package-lock @vitest/coverage-v8@3.2.7` at 2026-12-31 05:54 and 06:24 UTC ignored the lockfile and upgraded `aws-cdk-lib` to 2.280.1, `aws-cdk` to 2.1153.0 and `@aws-cdk/asset-awscli-v1` to 2.2.298. That changed the CDK `AwsCliLayer` asset hash, causing the 2026-12-31 release attempt to stop with exit 3 on `Galaxy-dev-WebHosting`: `PortalAssetsAwsCliLayerA49D67DC`, `PortalPagesAwsCliLayer2B3F6377`, `StudioAssetsAwsCliLayerC20A9212`, `StudioPagesAwsCliLayerE5DADC2C` (`AWS::Lambda::LayerVersion`) would be replaced. The layer replacement was **not** approved and no workaround was used.
- **Restore (by the director, before the release run):** `npm ci --ignore-scripts` in this worktree restored `aws-cdk-lib` 2.278.0, `aws-cdk` 2.1149.0 and `@aws-cdk/asset-awscli-v1` 2.2.297; `package.json` and `package-lock.json` are unchanged in git; `npm --prefix infra test -- --runInBand` → 36 suites, 823 passed; `npm --prefix infra run typecheck` and `npm --prefix infra run lint` are clean.
- **Rule:** never use `npm install --no-package-lock` in this worktree.

## Release

Command run **once** from this change's own checkout (not rerun after the smoke-script and docs fixes, because nothing deployed changed and the evidence check did not require it):

```bash
node scripts/release.mjs apply --target=dev
```

Exit code: **0** — output ended with `Released 44e9bafb to dev. Smoke test passed.`

- **Stacks released (26, all applied in dependency order, no stop):**
  1. `Galaxy-dev-Identity` (9 changes)
  2. `Galaxy-dev-ComponentIdentities` (15)
  3. `Galaxy-dev-IdentityAccess` (1)
  4. `Galaxy-dev-EventHub` (5)
  5. `Galaxy-dev-IntegrationHub` (7)
  6. `Galaxy-dev-ProductCatalog` (7)
  7. `Galaxy-dev-ServiceCatalog` (7)
  8. `Galaxy-dev-CpqSimulator` (3)
  9. `Galaxy-dev-InventorySync` (3)
  10. `Galaxy-dev-ProductOrdering` (7)
  11. `Galaxy-dev-ServiceOrdering` (5)
  12. `Galaxy-dev-PartySimulator` (3)
  13. `Galaxy-dev-PartyAccount` (3)
  14. `Galaxy-dev-ProjectManagement` (11)
  15. `Galaxy-dev-PortalEvents` (5)
  16. `Galaxy-dev-ModelRegistry` (3)
  17. `Galaxy-dev-HubSeed` (3)
  18. `Galaxy-dev-BillingBridge` (5)
  19. `Galaxy-dev-InventorySimulator` (1)
  20. `Galaxy-dev-NrmSimulator` (1)
  21. `Galaxy-dev-Orchestration` (9)
  22. `Galaxy-dev-EmailCaptureSimulator` (1)
  23. `Galaxy-dev-Notifications` (7)
  24. `Galaxy-dev-CosmosSimulator` (3)
  25. `Galaxy-dev-OsoSimulator` (3)
  26. `Galaxy-dev-WebHosting` (8)
- **Change-owned stack order:** `Galaxy-dev-Identity` (Cedar policies, migrations 0015–0021, seeded `customerProjectManager` role record) → `Galaxy-dev-IdentityAccess` (routes on the existing router Lambda) → `Galaxy-dev-WebHosting` (Studio `/tmf-api/identityAccessManagement/*` forwarding and `VITE_IDENTITY_ACCESS_API_BASE_URL` runtime config). All include the 2.278.0 library baseline; the release safety check passed.
- **Shared release smoke (`scripts/smoke-test.mjs`):** passed — health endpoint HTTP 200 `ok` (version `0621bb3f01db6672`); event-hub/product-catalog/service-catalog unauthenticated calls → TMF 401 `MissingToken`; add-intake-routing-and-agreement checks passed (CPQ `targetUrl` pointed at ProductOrdering then restored to the OrderIntakeStub); Studio and Portal deep links, security headers, scripts, sign-in settings, API passthrough and `web-origins` alignment all passed.
- **Outputs refreshed:** `infra/cdk-outputs.dev.json` (30 stacks). Key outputs: `IdentityAccessApiUrl = https://19poan7n3k.execute-api.us-east-2.amazonaws.com`, `StudioUrl = https://d3ilccxboutahx.cloudfront.net`, `PortalUrl = https://d1c89ifg7dyng9.cloudfront.net`.

## Seeded demo data and the smoke-script fix

The dev database holds deliberate seeded demo customer assignments created by `scripts/seed_pm_assignment_and_checklists.py` — these are **not stale rows and must never be deleted or changed**:

- `pm-1` (`b15b55b0-a051-70cb-7d1e-78487753dc77`) → `customer-a` (assigned 2026-12-29T20:03:58Z) and `customer-b` (assigned 2026-12-25T19:22:39Z);
- `pm-2` (`41cb1510-90f1-7080-9c42-36674fc8e5ec`) → `customer-a` and `customer-b` (assigned 2026-12-29T20:03:59Z);
- `pgm-1` supervises `pm-1` and `pm-2`;
- `galaxy-pm` → `customer-a` (seed, 2026-12-13).

`pm-3` is the seeded user with no direct customer assignment. The first live smoke run (2026-12-31, earlier attempt) assumed `pm-1` and `pm-2` had no direct coverage, so 6 of 26 checks failed (20 PASS / 6 FAIL) while the product behaved per spec with the seeded demo data; the data was left untouched. SMOKE-FIX-1 changed the smoke to use `pm-3` for every coverage assertion with the same strictness, create/delete temporary groups in a `finally` cleanup, and make project claiming opt-in (`--claim-project`, off by default); the runbook and demo docs were updated accordingly.

## Post-release live verification (task 10.2) — run sequentially, one at a time

### 1. Fixed live smoke `scripts/smoke_user_groups.py` — PASS (exit 0), run once

```bash
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_user_groups.py
```

No `--claim-project`, no other live suite. Result: **30 checks PASS, 0 FAIL — exit 0** (`smoke checks PASS`).

- **Static:** no deploy/destroy or shell command; no order submission or CPQ simulator path; docstring records dev rules, CPQ restore rule and flags; argparse exposes the documented flags.
- **Environment:** `GALAXY_POLICY_FORCE_FAIL` absent on the identity-access Lambda (503 fail-closed never forced in dev).
- **Admin and seeded data:** admin `GET /userGroupAuthority` → 200 `platformAdmin: true`, booleans only; seeded `customer-a`/`customer-b` demo records discovered.
- **`pm-3` precondition:** `pm-3` has no direct coverage (empty collection, 403 TMF `Error` on the `customer-b` record).
- **Caller with neither authority:** `pm-3` probe 200 `{platformAdmin: false, groupAdmin: false}`, group list 403 TMF `Error`.
- **Temporary pm-3-admin group:** admin creates "Smoke PM-3 admin group" (administered by `pm-3`, covered `customer-b`, no members) 201 + `Location`; `pm-3` probe `groupAdmin: true` and lists only its administered group; `pm-3` (admin, not member) is refused the `customer-b` record 403 TMF `Error` and sees an empty collection; admin deletes the temp group 204; `pm-3` has neither authority again (probe false/false, list 403 TMF `Error`).
- **Coverage flow:** admin creates "Smoke Connectivity PMs" with admin `pm-1`, covered `customer-b` 201 + `Location`; admin adds `pm-2` 201; `pm-1` probe `groupAdmin: true` and lists only its administered group; `pm-1` adds `pm-3` 201; on the next request `pm-3` reads the covered `customer-b` record (200) and sees only `customer-b` in its collection; `pm-3` `customer-a` record read refused 403 TMF `Error` with correlation id and no data; `pm-3` collection filtered to `customer-a` refused 403 TMF `Error`.
- **Group-admin refusal:** `pm-1` PATCH adding `customer-a` refused 403 TMF `Error` with correlation id; group still covers `customer-b` only.
- **Seed role:** `galaxy-pm` holds the `customerProjectManager` role record.
- **Project claim (opt-in):** skipped — `--claim-project` is off; no project claimed or created.
- **Delete and revocation:** admin deletes "Smoke Connectivity PMs" 204; group gone (admin GET 404 TMF `Error`, absent from list); `pm-3` no longer covers `customer-b` (403 TMF `Error` on the record and empty 200 collection on the next request).
- **Cleanup:** every temporary smoke group was deleted (2 groups created and deleted; also cleaned after a failed leg by design).

### 2. Post-smoke state confirmations — PASS

- **Groups:** `identity_user_group`, `identity_user_group_admin`, `identity_user_group_member`, `identity_user_group_customer` all **0 rows**; no "Smoke PM-3 admin group" or "Smoke Connectivity PMs" left (both temporary group ids confirmed deleted).
- **Seeded demo assignments untouched:** all five assignments unchanged with their original timestamps — `galaxy-pm` → `customer-a`; `pm-1` → `customer-a`, `customer-b`; `pm-2` → `customer-a`, `customer-b` (no seed change, no stale cleanup).
- **Globex project:** `38e1ef41-94b2-4b21-b240-6466f478e3df` remains unassigned (`ownerUserId: null`, `customer-b`) — read-only GET 200.
- **No order submitted:** the smoke's static order-submission check PASS; no order created by this smoke. CPQ simulator `targetUrl` verified at `https://fc5n3l2qu0.execute-api.us-east-2.amazonaws.com` = `Galaxy-dev-OrderIntakeStub.ApiEndpoint` (untouched; the release's delivered shared smoke restores it after its own order leg).
- **`GALAXY_POLICY_FORCE_FAIL`:** absent on the single identity-access Lambda `Galaxy-dev-IdentityAccess-IdentityAccessFunction32-d5513VtijM7G` (9 env vars, key absent) — smoke PASS and independent `get-function-configuration` check.
- `tests/integration/test_project_management_dev.py` was **not run** (forbidden).

### 3. Real Verified Permissions checks — PASS (33/33, re-verified in this attempt against the deployed store)

- **Store:** `BjbiNEaHgmrgYgNCMyegvf`; validation mode **OFF**; Cedar version **CEDAR_4**; 89 live policies in the shared store. The five new group policies are present (`name/groupAdminManageMembership`, `name/groupAdminReadUserGroupCollection`, `name/groupAdminReadUserGroup`, `name/groupAdminSearchDirectoryUsers`, `name/userGroupAuthorityRead`) plus the two additive party-account permits (`name/partyReadCollectionProgramManager`, `name/partyReadAssignedRecordProgramManager`).
- **`.isEmpty()` result:** accepted and evaluated correctly by the deployed engine (non-empty `administeredGroups` → ALLOW on collection and search; empty set → DENY; missing context → DENY). The documented `containsAny(context.administeredGroups)` fallback is **not needed**; no policy change or routing required.
- **33 sequential `verifiedpermissions.is_authorized` cases with the product's exact request shape — 0 mismatches:**
  - Admin allow (6): `manageUserGroup`, `readUserGroup` item/collection, `searchDirectoryUsers`, `manageGroupMembership`, `readUserGroupAuthority` → ALLOW.
  - Group-admin item (4): target in `administeredGroups` → ALLOW; other group → DENY; missing `administeredGroups` → DENY; missing `targetGroup` → DENY.
  - Group-admin collection (3): non-empty set ALLOW; empty set DENY; missing context DENY.
  - Group-admin search (3): non-empty set ALLOW; empty set DENY; missing context DENY.
  - Group-admin membership (3): own group ALLOW; other group DENY; missing `targetGroup` DENY.
  - Group-admin `manageUserGroup` → DENY (no explicit permit).
  - Plain user / no authority (4): collection empty set DENY; item DENY; `manageUserGroup` DENY; authority probe ALLOW (any authenticated User, booleans only).
  - M2M Client (4): collection, search, authority, `manageUserGroup` → DENY, zero evaluation errors (`principal is User` guard).
  - party-account `programManager` permits (5): PGM collection ALLOW; PGM `PartyRecord` in coverage ALLOW; PGM `PartyRecord` out of coverage DENY; plain user collection DENY; Client collection DENY.
- **Policy outage 503 — not induced live:** the shared policy store was not disturbed and no failing-policy toggle was set; the fail-closed 503 mapping is covered by the smoke `--self-check` and the delivered unit/contract/security suites, and `GALAXY_POLICY_FORCE_FAIL` is absent on the identity-access Lambda.
- **End-to-end search path (read-only API checks):** admin `GET /user?search=pm-` → 200, 4 matching users (User fields only, no roles/assignments); admin whitespace search → 400 `InvalidInput`; `pm-1` `GET /user?search=pm-` → 403 TMF `Forbidden` with exact `X-Correlation-Id` echo and no data.

### 4. Dev-cluster DSQL checks — PASS (re-verified in this attempt)

- **`lower(email) LIKE %s ESCAPE '\'`:** works on the dev cluster — case-insensitive match true; escaped literal `%` matches only `100%`, not `1000`; escaped literal `_` matches only `a_b`, not `axb`; the exact active-user search query shape returns 3 rows for `%pm-%`; `email IS NULL` never matches (0). No fallback needed.
- **`CHECK (length(name) BETWEEN 1 AND 200)`:** both constraints present as `ck_identity_user_group_name` and `ck_identity_user_group_name_norm` with clause `(((length(name) >= 1) AND (length(name) <= 200)))`; empty and 201-character names rejected with `CheckViolation`; 200-character name accepted inside a rolled-back transaction (no row persisted; group tables remain 0). No fallback needed.

## Routed defects

None. The first live smoke's 6 failures were a smoke-script assumption mismatch on seeded demo data (product behaved per spec, data untouched), resolved by SMOKE-FIX-1 (fixed smoke exit 0) and the SMOKE-DOCS update.

## Cost / idle note

No hourly-charged or always-on resource, no new queue, secret, table, function or stack is introduced by this change (idle cost ≈ $0). The release script reported no standing charge.

## Rollback guidance

The change is additive. Redeploying the previous stack versions restores prior behaviour; the new tables and rows remain harmlessly; removing the additive permits fails closed; no data migration down. All 26 released stacks are at `44e9bafb` and healthy. Seeded demo assignments are data and are never removed by rollback.

## Cleanup command (human-only, not run)

`node scripts/release.mjs teardown --target=dev` — run by a person in a terminal; prompts for confirmation. No teardown or delete command was run. No commit or push was made by this agent.

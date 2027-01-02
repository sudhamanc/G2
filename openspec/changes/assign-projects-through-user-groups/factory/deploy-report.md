# Deploy report: `assign-projects-through-user-groups`

- **Stage:** deploy — task 13.1 (operator release gate). Task 13.2 (post-release dev
  verification) has **not** run and must wait for a successful release.
- **Target:** `dev` — profile `aws-toolkit`, region `us-east-2`.
- **Checkout:** `change/assign-projects-through-user-groups` at
  `c0d9b692` (merged `origin/main` `2f2a4f62`, reconciled guards, review reports;
  evidence check green with digest `d38eb0a3`, `testRun c0efe8e3:1`,
  `validationRun 0d1e1b97:1`).
- **Verdict:** **BLOCKED — exit 3 safety stop.** The release command ran once and
  refused to deploy because the branch is behind `origin/main`. Dev was left
  untouched.
- **Recorded at:** 2027-01-01
- No secret value was read or recorded; only identifiers, counts and the printed
  messages appear below.

## 1. Preflight (not deployment)

| Check | Command | Result |
|---|---|---|
| Synth (cdk-nag) | `npm --prefix infra run synth` | **PASS (exit 0)** — `Successfully synthesized to …/infra/cdk.out`, 31 stacks; zero cdk-nag findings and no new suppression. Only the two acknowledged `INFO` annotations (`Annotation::aws-lambda:Function.DurableConfig` on `Galaxy-dev-Orchestration/PlanItemFunction` and `Annotation::aws-cdk-lib.aws-bedrockagentcore:containerUriValidationSkipped` on `Galaxy-dev-AgentRuntime`). |
| Project-management bundle parity | `uv run --directory infra/lambda/project-management-migrations pytest tests -q` | **PASS** — 17 passed (bundle pins `0160`–`0169`, byte-identical to the service migrations). |
| Identity bundle parity | `uv run --directory infra/lambda/migrations pytest tests -q` | **PASS** — 13 passed (bundle pins `0022`, byte-identical to the service migration). |
| Docker | `docker info --format '{{.ServerVersion}}'` | **PASS** — engine running (29.10.2), so the agent runtime image build is available to the release. |

## 2. Release run — attempt 1, exit 3 (BLOCKED)

The only deployment command form used: `node scripts/release.mjs apply --target=dev`,
run from the checkout root once, with no pipes and no redirects.

- **Command:** `node scripts/release.mjs apply --target=dev`
- **Exit code:** `3`
- **Printed output (verbatim):**

```text
STOPPED
This branch is behind origin/main. Merge main first, or the release undoes merged work.

Exit code: 3
```

- **What happened:** the script's safety check stopped the release **before any
  stack was deployed**. No change set was created, no stack was updated and no
  AWS resource was touched. **Stacks updated: none.**
- **Cause:** `HEAD` is `c0d9b692`; `origin/main` is now `c4c716df`
  (`docs(roadmap): reserve ADR 0057 for per-agent tool configuration`). The
  branch is **1 commit behind** `origin/main`, and that commit touches only
  `docs/roadmap/`.
- **Handling:** per AGENTS.md §4.4 an exit 3 that asks for `main` is resolved by
  merging main and releasing again; the release command was **not** retried, and
  no merge was performed here (git writes belong to the director). Escalated to
  the director for the merge of `origin/main` into `change/assign-projects-through-user-groups`
  and a subsequent single release through the operator gate.

### Planned release order (not executed; for the successful run)

1. **`Galaxy-dev-Identity`** — Cedar reference schema additions (`GroupQueue`,
   `GroupTarget`, `AssignmentTarget`; `readAssignmentTarget`; `GroupQueue` in
   `readProjectData.appliesTo`; `GroupQueue` and `GroupTarget` in
   `manageProjectAssignment.appliesTo`; validation stays `OFF`, policy count
   unchanged) and the identity migration bundle including
   `0022_identity_user_display_name.sql` (`identity_user.display_name text`,
   nullable).
2. **`Galaxy-dev-ProjectManagement`** — migrations `0160`–`0169` (owner-group
   column, one-owner two-column `CHECK` NOT VALID + `ALTER TABLE ASYNC …
   VALIDATE CONSTRAINT`, group-queue and `unassigned_v2` partial indexes,
   `DROP INDEX` of the superseded unassigned index, history group columns +
   nullable `owner_user_id`, rule `target_group_id` + nullable `target_user_id`
   and the exactly-one `CHECK`) and the five additive Cedar policies
   (project-management policy count 15 → 20):
   `ProjectManagementGroupQueueAssign`, `ProjectManagementGroupQueueClaim`,
   `ProjectManagementGroupQueueReadGroup`,
   `ProjectManagementGroupQueueReadCollection`,
   `ProjectManagementReadAssignmentTarget`, plus the two in-place `has`-guards.
   `GET /groupQueue` and `GET /assignmentTarget` attach to the delivered router
   Lambda — no new IAM statement.
3. **`Galaxy-dev-IdentityAccess`** — one new IAM statement `ssm:GetParameter` on
   the exact ARN `arn:aws:ssm:us-east-2:<account>:parameter/galaxy/dev/project-management/api-endpoint`
   and the new environment variable `GALAXY_PM_API_ENDPOINT_PARAMETER`.
4. **`Galaxy-dev-WebHosting`** — the two new props wired by the two
   `infra/bin/galaxy.ts` lines (`eventHubApiEndpoint`, `portalLiveChannelUrl`),
   the Studio `/tmf-api/event/*` behavior toward the event hub, the Studio
   runtime key `VITE_EVENT_HUB_API_BASE_URL: '/'`, and the Portal runtime key
   `VITE_APPSYNC_EVENTS_URL` with its single `wss://<host>` `connect-src` entry.

## 3. Cost and idle note

No new queue, secret, table, Lambda, distribution or hourly-charged resource is
added by this change (the hosting change is two props, one CloudFront behavior
and CSP/runtime-config text on the delivered distributions; migrations and
policies are additive). Idle cost stays ≈ $0; nothing has an always-on charge.

## 4. Rollback guidance (for the successful release)

- Redeploy the previous stack versions for `Galaxy-dev-Identity`,
  `Galaxy-dev-ProjectManagement`, `Galaxy-dev-IdentityAccess` and
  `Galaxy-dev-WebHosting` (CloudFormation rollback on a failed deploy is
  automatic).
- The additive columns (`identity_user.display_name`, owner-group columns),
  constraints, indexes and the five Cedar policies are harmless when left in
  place; reverting code does not require removing them.
- Reverting hosting restores the Portal "Live updates are not configured"
  banner (the runtime key is absent) and removes the Studio event-hub path;
  `infra/bin/galaxy.ts` is reverted in the next holder's turn.
- Dev teardown is human-only and needs a person in a terminal.

## 5. Task 13.2 (post-release dev verification) — not started

13.2 runs only after a release exits 0 (one live suite at a time, sequential,
never during a release): real Verified Permissions results for the five new
policies (`.isEmpty()` vs `containsAny`), the two-column `CHECK` and `DROP
INDEX` forms on the dev cluster, the deletion guard (409 / 204 / 503), the live
seed and `scripts/smoke_assign_through_groups.py`, and the hosted Portal
runtime config / live-channel banner check. All of it is **pending** a
successful release.

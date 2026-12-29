# Deploy report — add-pm-assignment-and-checklists (dev)

- Stage: deploy · Agent: devops-engineer · Date: 2026-12-29
- Run: `49ac727d-4663-4300-a871-9fc782d98286` (attempt 1) · release run 5
- Checkout: branch `change/add-pm-assignment-and-checklists`, commit released
  `b827bae294cff6e4a4fe6f30e85471916d8462a5` (`b827bae2`, on top of
  `50d4f308`: DEPLOY-09 claim rule, DEPLOY-10 ui-kit transport,
  DEPLOY-07/08 smoke parser/leg-3/fake guard, DEPLOY-08 runbook wording,
  test cycle 10, review records)
- Environment: dev, account 203407759531, Region us-east-2 (CloudFront/WAF in
  us-east-1 only, as allowed by AGENTS.md §7)
- **Status: PASS — release applied (exit 0), seed x2 idempotent (`creates=0`),
  all ten dev smoke legs PASS (`smoke checks PASS`, exit 0) on the first run
  (no retry).**

Release history for this change:

| Run | Commit | Result |
|---|---|---|
| 1 (`84eba9c5`) | `6c0fa1d6` | apply 0; seed 404 missing `/programAssignment` routes → DEP-01 fixed (`bc5e9ba2`); smoke not run |
| 2 (`dd5b5e53`) | `0d3055f6` | apply 0 (28 stacks); seed x2 idempotent; smoke leg 1 failed — CPQ targetUrl at OrderIntakeStub → DEPLOY-02 fixed (`f9a27229`) |
| 3 (`d7e9cb7f`) | `0bf25cd5` | apply 0 (Baseline + PortalEvents); seed x2 creates=0; smoke leg 1 failed — legacy orderFeed reuse → DEPLOY-06 fixed (`11817413`) |
| 4 (`977b9891`) | `84337ac1` | apply 0 (Baseline + PortalEvents); seed x2 creates=0; smoke run 1 transient 503, run 2 three failures → DEPLOY-07/08/09/10 fixed (`46fb0e0f`, `2217cfef`, `50d4f308`) |
| 5 (`49ac727d`) | `b827bae2` | apply 0 (Baseline + ProjectManagement + PortalEvents); seed x2 creates=0; all 10 smoke legs PASS — this report |

## 1. Release command and result (run 5)

`node scripts/release.mjs apply --target=dev` — **exit 0**, ending
`Released b827bae2 to dev. Smoke test passed.`

- Built `@galaxy/studio` and `@galaxy/project-portal`, synthesized 30 stacks
  (cdk-nag clean), passed the change-set safety checks (no deletion, no
  replacement, no standing-charge resource), refreshed
  `infra/cdk-outputs.dev.json` (30 stacks) and passed the built-in
  `scripts/smoke-test.mjs`: health HTTP 200 (`status "ok"`, opaque version
  `ba27ae8c4bd6cbb3`), the three unauthenticated TMF 401 probes, the
  `add-intake-routing-and-agreement` checks, and the Studio/Portal hosting
  checks.
- Nothing was deleted or replaced.

### Stacks changed in run 5

`apply` listed 15 candidate stacks; **3 applied changes**, 12 reported
`nothing to change`, 15 were unchanged:

- `Galaxy-dev-ProjectManagement` — **9 changes** (DEPLOY-09 claim-on-owned-row
  authorize/409 rule; PM API Lambda code published + version/deployment).
- `Galaxy-dev-PortalEvents` — 2 changes (template/code-asset refresh).
- `Galaxy-dev-Baseline` — 3 changes (build-version code-asset refresh; health
  opaque version `ba27ae8c4bd6cbb3`).
- `Galaxy-dev-WebHosting` was not in the candidate list / unchanged (the
  DEPLOY-10 ui-kit live-transport fix did not change the built Portal/Studio
  bundle hashes; built-in hosting smoke passed).
- `Galaxy-dev-IdentityAccess`, `Galaxy-dev-Identity`, `Galaxy-dev-EventHub`,
  `Galaxy-dev-Foundation`, `Galaxy-dev-PortalEvents` (no resource semantics)
  remained as deployed; no infra resources were created, deleted or replaced
  in run 5. All 30 stacks remain deployed.

### Deployed API verification (carried from run 2; stacks unchanged)

The identity-access HTTP API (`19poan7n3k`) exposes **25 route keys** including
GET/POST `/tmf-api/identityAccessManagement/v1/programAssignment` and
GET/DELETE `/programAssignment/{id}` (25 = 25 path+method pairs of
`contracts/openapi/identity-access.yaml`). Migrations `0029`–`0051`
(ProjectManagement) and `0013`/`0014` (Identity) remain applied
(`UPDATE_COMPLETE`); task 11.3 is not applicable — **no DSQL table grants were
applied or claimed**.

## 2. Deployed endpoints and URLs (from `infra/cdk-outputs.dev.json`)

| Output | Value |
|---|---|
| `Galaxy-dev-ProjectManagement.ApiEndpoint` (+ `/tmf-api/projectManagement/v5`) | https://qxxnzyqq9c.execute-api.us-east-2.amazonaws.com |
| `Galaxy-dev-IdentityAccess.IdentityAccessApiUrl` (+ `/tmf-api/identityAccessManagement/v1`) | https://19poan7n3k.execute-api.us-east-2.amazonaws.com |
| `Galaxy-dev-Identity.UserPoolId` / `UserPoolClientId` | `us-east-2_3BBv9iAnf` / `1tcqhgke86atd82sm7vtdavg33` |
| `Galaxy-dev-PortalEvents.EventsApiRealtimeEndpoint` | wss://cdcdne52kbe4rhf6fw35ug77je.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime |
| `Galaxy-dev-PortalEvents.EventsApiHttpEndpoint` | https://cdcdne52kbe4rhf6fw35ug77je.appsync-api.us-east-2.amazonaws.com/event |
| `Galaxy-dev-PortalEvents.BridgeQueueUrl` | https://sqs.us-east-2.amazonaws.com/203407759531/galaxy-eventhub-portal-events |
| `Galaxy-dev-WebHosting.PortalUrl` | https://d1c89ifg7dyng9.cloudfront.net |
| `Galaxy-dev-WebHosting.StudioUrl` | https://d3ilccxboutahx.cloudfront.net |
| `Galaxy-dev-ProductOrdering.ApiEndpoint` | https://2mqr2tfovf.execute-api.us-east-2.amazonaws.com |
| `Galaxy-dev-OrderIntakeStub.ApiEndpoint` | https://fc5n3l2qu0.execute-api.us-east-2.amazonaws.com |
| `Galaxy-dev-Baseline.HealthEndpointUrl` | https://8f2fqw6wx6.execute-api.us-east-2.amazonaws.com/health |

No secret values, tokens or passwords are included in this report.

## 3. Seed result — PASS, idempotent (already-seeded environment)

```bash
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/seed_pm_assignment_and_checklists.py \
  --api-url https://qxxnzyqq9c.execute-api.us-east-2.amazonaws.com/tmf-api/projectManagement/v5 \
  --identity-api-url https://19poan7n3k.execute-api.us-east-2.amazonaws.com/tmf-api/identityAccessManagement/v1
```

- **First run — exit 0:**
  `seed complete: creates=0 by_kind={'roles': 0, 'users': 0, 'user_roles': 0, 'customer_assignments': 0, 'supervision': 0, 'templates': 0, 'rules': 0} deactivated=0`
- **Second run (idempotency) — exit 0:** identical `creates=0` for every kind.

## 4. Dev smoke gate — PASS (first run, no retry)

```bash
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_pm_assignment_and_checklists.py
```

**Exit 0**, every line `PASS`, ending `smoke checks PASS`. Run once; no
transient failure occurred.

| Leg | Result |
|---|---|
| 1. order → queue | PASS — accepted order appears in summary-only queue; reused active unassigned orderFeed project `5a7fbdca-69e5-42e4-9886-c93c107a30f6` (active, customer-a, no sites/tasks) |
| 2. two-claim race | PASS — fresh project `ae02d64f-c099-47b0-afb8-942712e74c4c` created; statuses `[200, 409]`, loser reason `AlreadyClaimed`; winner owns project and it left the queue; reusable orderFeed project stays unassigned after the race |
| 3. recall events | PASS — `recall delivers ProjectTaskAssignmentChangeEvent (state event best-effort per m-3409)`; accepted=True, events `[galaxy.project-management.ProjectTaskAssignmentChangeEvent]`, `stateEvent=absent` (bridge batch split; accepted per m-3409) |
| 4. follow-ups | PASS — keys `['projects','tasks']` only, no `checklistItems`; caller-scoped |
| 5. readiness gate | PASS — 409 `OpenMandatoryChecklistItems` naming 2 open mandatory items, stays pending, then 200 `ready` once complete (optional open does not block) |
| 6. closure refusal order | PASS — `NoClosureChecklist`, `MissingCustomerAcceptance`, `OpenMandatoryClosureItems` (2 items), closure template deactivated/reactivated |
| 7. acceptance immutable | PASS — acceptance captured with actor/time/evidence; PATCH/DELETE 409 `ImmutableRecord`; second capture 409; record unchanged after closure; closure succeeds |
| 8. overdue scoping | PASS — pm-1 own only, pm-2 own only, pgm-1 supervised union, admin and internalReadOnly all; all five fields present |
| 9. read-only refusal | PASS — internalReadOnly 403 on queue/claim/readiness/rule maintenance/checklist completion; reads any customer's project 200 |
| 10. AppSync own-channel / cross-user | PASS — pm-1 receives the transfer event on `/users/{pm-1}/followups`; pm-2 refused (UnauthorizedException) |

Also PASS: `CPQ simulator targetUrl restored to its prior value —
targetUrl=https://fc5n3l2qu0.execute-api.us-east-2.amazonaws.com` (order leg
repoint/restore). Not run per deployment rules:
`tests/integration/test_project_management_dev.py` (not approved for dev),
Playwright e2e against dev.

## 5. Retained resources and cost basis

All 30 `Galaxy-dev-*` stacks stay deployed. No new resources were created in
run 5. Resources delivered by this change (live since run 1):

- `Galaxy-dev-PortalEvents`: AppSync Events API (`PortalEventsApi03C62076`) +
  namespaces `/projects/{projectId}` and `/users/{userId}/followups` + 1
  AppSync API key, 1 Secrets Manager secret (placeholder), SQS bridge queue
  `galaxy-eventhub-portal-events` + DLQ, 2 component Lambdas + 1 hub
  registration Lambda and their 14-day log groups.
- Additive DSQL rows/schema and additive Cognito/Verified Permissions entries.

Idle-cost assessment:

- **No new always-on or hourly-charged resource**; the release safety check
  reported none. AppSync Events, SQS, Lambda, API Gateway and DynamoDB are
  pay-per-request.
- Small standing per-item charges: the Secrets Manager secret (per-secret
  monthly) and pre-existing baseline resources (CloudFront distributions, the
  us-east-1 WAFv2 web ACL, the shared DSQL cluster, Cognito/VP).
- Tags on the new stack and Lambdas: `project=galaxy`, `env=dev`,
  `component=portal-events`.

## 6. Rollback notes (not executed)

- Reverse the operator gate (additive only): destroy `Galaxy-dev-PortalEvents`
  (`cd infra && npx cdk destroy Galaxy-dev-PortalEvents --profile aws-toolkit`);
  redeploy previous code of `Galaxy-dev-Identity`, `Galaxy-dev-IdentityAccess`
  and `Galaxy-dev-ProjectManagement`; seed data is DSQL rows removed via the
  APIs/migrations.
- No rollback performed; all release safety checks found no deletion or
  replacement.

## 7. Cleanup command (human-only)

```bash
node scripts/release.mjs teardown --target=dev
```

Runs only in a person's terminal (prompts for `delete dev`); it deletes every
`Galaxy-dev` stack and its data. Not run by the agent.

## 8. Residuals (non-blocking, carried)

- **DEPLOY-04 (minor, devops-engineer):** the shared agreement-path smoke
  creates an order for unregistered `cust-1`, producing party-account 404 /
  DLQ noise in the PM consumer; operational only.
- **CR-17 (minor, devops-engineer):** leg 6 deactivates/reactivates the seeded
  closure template without try/finally; a mid-toggle failure leaves it
  inactive for the next retry (self-recovering on the retry's own leg 6).
- **CR-18 (minor, frontend-developer):** `packages/ui-kit/src/live/transport.ts`
  array branch of `collectEventEnvelopes` not depth-bounded; deep nested-array
  frame can throw RangeError (frame dropped, socket stays connected).
- **CR-19 (minor, tech-writer):** `services/project-management/README.md:222`
  claim authorization wording stale after DEPLOY-09.
- **SEC-04 (minor, technical-designer):** after DEPLOY-09, a queue-role caller
  knowing a project UUID can distinguish closed vs active for an owned
  out-of-scope project (one lifecycle bit; same class as accepted TM-4
  existence oracle); record in TM-4/design.
- **SEC-05 (minor, frontend-developer):** advisory nit on ui-kit event
  normalizer depth handling (related to CR-18).
- **CR-12 (minor, backend-developer, m-4564):** malformed UUID filter →
  TMF 500 fail-closed.

## 9. Result

The 13.4 dev operator gate is **complete**: release applied (exit 0), seed
idempotent (`creates=0` twice), all ten smoke legs PASS (`smoke checks PASS`,
exit 0). The change is ready for archive/integration per the factory process;
dev resources are retained for the human's keep-or-clean-up decision (cleanup
command in §7).

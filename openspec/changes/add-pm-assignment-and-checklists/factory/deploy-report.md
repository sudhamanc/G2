# Deploy report — add-pm-assignment-and-checklists (dev)

- Stage: deploy · Agent: devops-engineer · Date: 2026-12-29
- Run: `977b9891-c057-4585-90a6-8be778b75279` (attempt 1) · release run 4
- Checkout: branch `change/add-pm-assignment-and-checklists`, commit released
  `84337ac1a384839e3586ba7d203095c31c013a56` (`84337ac1`, on top of
  `0bf25cd5`: DEPLOY-05/06 + CR-14/15/16/13 smoke fixes, test cycles 8/9,
  review records)
- Environment: dev, account 203407759531, Region us-east-2 (CloudFront/WAF in
  us-east-1 only, as allowed by AGENTS.md §7)
- **Status: CHANGES_REQUESTED — release applied (exit 0), seed x2 idempotent
  (`creates=0`), dev smoke gate FAILED (tried twice): run 1 hit transient 503s
  during the claim race; run 2 completed with 3 failing checks (two-claim race
  403, recall event subscription, AppSync own-channel).**

Release history for this change:

| Run | Commit | Result |
|---|---|---|
| 1 (`84eba9c5`) | `6c0fa1d6` | apply 0; seed 404 missing `/programAssignment` routes → DEP-01 fixed (`bc5e9ba2`); smoke not run |
| 2 (`dd5b5e53`) | `0d3055f6` | apply 0 (28 stacks); seed x2 idempotent; smoke leg 1 failed — CPQ targetUrl at OrderIntakeStub → DEPLOY-02 fixed (`f9a27229`) |
| 3 (`d7e9cb7f`) | `0bf25cd5` | apply 0 (Baseline + PortalEvents); seed x2 creates=0; smoke leg 1 failed — legacy orderFeed reuse → DEPLOY-06 fixed (`11817413`) |
| 4 (`977b9891`) | `84337ac1` | apply 0 (Baseline + PortalEvents); seed x2 creates=0; smoke run 1 transient 503, run 2 three assertion failures → this report |

## 1. Release command and result (run 4)

`node scripts/release.mjs apply --target=dev` — **exit 0**, ending
`Released 84337ac1 to dev. Smoke test passed.`

- Built `@galaxy/studio` and `@galaxy/project-portal`, synthesized 30 stacks
  (cdk-nag clean), passed the change-set safety checks (no deletion, no
  replacement, no standing-charge resource), refreshed
  `infra/cdk-outputs.dev.json` (30 stacks) and passed the built-in
  `scripts/smoke-test.mjs`: health HTTP 200 (`status "ok"`, opaque version
  `20b02fd48b0dee17`), the three unauthenticated TMF 401 probes, the
  `add-intake-routing-and-agreement` checks, and the Studio/Portal hosting
  checks.
- Nothing was deleted or replaced.

### Stacks changed in run 4

`apply` listed 14 candidate stacks; **2 applied changes**, 12 reported
`nothing to change`, 16 were unchanged:

- `Galaxy-dev-Baseline` — 3 changes (build-version code-asset refresh; health
  opaque version `20b02fd48b0dee17`).
- `Galaxy-dev-PortalEvents` — 2 changes (template/code-asset refresh).

No resource semantics changed (the delta since run 3 is scripts then runbook
docs then tests/review records only); no infra resources were created, deleted
or replaced in run 4. All 30 stacks remain deployed.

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

Command (explicit URLs; defaults resolve the same from outputs):

```bash
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/seed_pm_assignment_and_checklists.py \
  --api-url https://qxxnzyqq9c.execute-api.us-east-2.amazonaws.com/tmf-api/projectManagement/v5 \
  --identity-api-url https://19poan7n3k.execute-api.us-east-2.amazonaws.com/tmf-api/identityAccessManagement/v1
```

- **First run — exit 0:**
  `seed complete: creates=0 by_kind={'roles': 0, 'users': 0, 'user_roles': 0, 'customer_assignments': 0, 'supervision': 0, 'templates': 0, 'rules': 0} deactivated=0`
- **Second run (idempotency) — exit 0:** identical `creates=0` for every kind.
- Expected: the run-2 seed created every row; dev is already seeded.

## 4. Dev smoke gate — FAILED after retry

Command:

```bash
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_pm_assignment_and_checklists.py
```

**Run 1 (exit 1):** failed during leg 2 — two-claim race `statuses=[503, 503]`
and 14 subsequent failures (claim winner owner None, task/checklist/acceptance
checks cascading). `ProjectManagementApiAccessLogs` at 21:49:20Z show two
`POST` 503 and one `GET` 503 (response length 33), while PM API function logs
have no handler invocation for those requests; PM consumer was running
alongside order fan-out. This is a transient API Gateway/Lambda concurrency
throttle in the dev 10-concurrency limit window, not a handler error. The
script restored the CPQ targetUrl and left the reusable orderFeed project
unassigned, so a clean retry was supported and run.

**Run 2 (exit 1):** completed all legs with **3 failing checks**:

```text
FAIL  two-claim race: exactly one 200 and one 409 AlreadyClaimed — statuses=[200, 403] loserReason=
FAIL  recall emits both ProjectTaskAssignmentChangeEvent and ProjectTaskStateChangeEvent — accepted=True events=['None']
FAIL  AppSync own-channel works: pm-1 receives the transfer event on /users/{pm-1}/followups — accepted=True refused=
```

All other printed legs PASS, including leg 1 (order→queue reused
`5a7fbdca-69e5-42e4-9886-c93c107a30f6`), fresh project creation
`48ae3ad1-c1c2-469c-92e2-2b63df7d6487` and its claim by the winner, the
orderFeed-stays-unassigned check, readiness gate, closure refusal order,
acceptance immutability and closure, overdue scoping, read-only refusal, and
CPQ targetUrl restore (`PASS CPQ simulator targetUrl restored to its prior
value — targetUrl=https://fc5n3l2qu0.execute-api.us-east-2.amazonaws.com`).

### Findings from run 2

1. **DEPLOY-07 (blocker, devops-engineer — `scripts/smoke_pm_assignment_and_checklists.py`) — AppSync WebSocket frame parsing.**
   `LiveSubscription.wait_until` (lines 1698-1699) does
   `for raw in frame.get("event") or []` and assumes a list. The live AppSync
   Events endpoint delivers the data frame's `event` field as a **JSON string**
   (a single object, e.g. 435 characters, Python type `str`), not an array of
   JSON-string items. The loop iterates characters, `json.loads` fails on each
   single character and appends `{"raw": "<char>"}` dicts (327/333 entries for
   one event), so `event.get("type")` is `None` and the predicates never match.
   This causes the leg-3 recall event check (`events=['None']`) and the leg-10
   own-channel check (`received=False`). Bridge logs confirm publication:
   `ProjectTaskAssignmentChangeEvent` published channels=2 at 21:52:39.628Z and
   the transfer event published channels=3 at 21:54:03.543Z.
   Fix: handle `frame["event"]` as either a list of JSON strings or a single
   JSON string (parse object, or if it is a JSON array parse its elements).
   **Related risk DEPLOY-10 (major, frontend-developer, `packages/ui-kit/src/live/transport.ts:270-271`):**
   the UI live transport requires `Array.isArray(events)` and would likewise
   ignore a string `event` field; the real portal live updates are therefore
   likely broken in the live environment (Playwright dev-env e2e was skipped).
   Also `apps/project-portal/src/lib/events/transport.ts` uses the same
   underlying transport.

2. **DEPLOY-08 (blocker, devops-engineer — `infra/lambda/portal-events-bridge`) — recall `ProjectTaskStateChangeEvent` dropped in a separate SQS batch.**
   Bridge logs at 21:52:36.449Z, 21:52:37.395Z and 21:52:39.440Z show
   `no routable target type=ProjectTaskStateChangeEvent subject=ad20fb8c-2afe-4cb7-a8f7-9004fb250b25`.
   The recall's state event arrived in separate SQS batches from its paired
   `ProjectTaskAssignmentChangeEvent` (published 21:52:39.628Z), so the bridge's
   same-batch hint found no project id and dropped the state event. The project
   channel therefore received only the assignment event; leg 3 requires both
   (`runbook §3u`). This is not fixed by DEPLOY-07; the state event must reach
   `/projects/{projectId}` when delivered in its own batch (persistent
   task→project resolution / routing) or the smoke leg/runbook must be
   reconciled with accepted residual m-3409.

3. **DEPLOY-09 (blocker, backend-developer — `services/project-management/src/project_management/assignment.py:150-159`) — claim race loser returns 403 instead of 409 AlreadyClaimed.**
   Two concurrent claim requests on fresh project `48ae3ad1…` at
   21:52:33.643Z and 21:52:33.653Z returned `[200, 403]` (not `[200, 409]`).
   `_authorize_assignment` chooses `ProjectRecord` with `manageProjectAssignment`
   when the loaded row has an owner. When the loser loads the row after the
   winner's claim commit, the non-owner PM is refused 403 before
   `domain.assignment.claim_project` runs its conditional
   `UPDATE … WHERE owner_user_id IS NULL` and returns 409 `AlreadyClaimed`.
   Contract `/customerProject/{id}/claim` 409 and the smoke/runbook leg require
   one 200 and one 409 `AlreadyClaimed`.

### Smoke legs (run 2)

| Leg | Result |
|---|---|
| 1. order → queue | PASS (`5a7fbdca…`, summary-only, active, customer-a) |
| 2. two-claim race + claim ownership/queue checks | FAIL — statuses `[200, 403]`; owner/queue PASS; orderFeed-stays-unassigned PASS |
| 3. recall emits both events | FAIL — parser bug `events=['None']` (DEPLOY-07) and state event dropped in separate batch (DEPLOY-08) |
| 4. follow-ups show projects + tasks only | PASS |
| 5. readiness gate | PASS (fresh claimed project has handoff checklist; 409 naming open items, then ready) |
| 6. closure refusal order | PASS (`NoClosureChecklist`, `MissingCustomerAcceptance`, `OpenMandatoryClosureItems`, template toggle) |
| 7. acceptance capture immutable + closure | PASS |
| 8. overdue scoping per role | PASS |
| 9. read-only refusal | PASS |
| 10. AppSync own-channel / cross-user refusal | FAIL — own-channel `received=False` (DEPLOY-07 parser); cross-user refusal PASS |

Not run per deployment rules: `tests/integration/test_project_management_dev.py`
(not approved for dev), Playwright e2e against dev.

### Diagnostic note

Read-only probes plus five small diagnostic manual projects named
`Smoke debug …` (customer-a) were created during investigation to capture the
AppSync frame shape (raw `event` field type `str`, valid JSON payload). They
are harmless manual projects in the queue/owned; the reusable orderFeed project
`5a7fbdca…` remained unassigned and no orderFeed state changed.

## 5. Retained resources and cost basis

All 30 `Galaxy-dev-*` stacks stay deployed; dev left as-is after the smoke
failures. No new resources were created in run 4. Resources delivered by this
change (live since run 1):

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

## 8. Residuals and required next steps

- **DEPLOY-04 (minor, devops-engineer):** the shared agreement-path smoke
  creates an order for unregistered `cust-1`, producing party-account 404 /
  DLQ noise in the PM consumer; operational only.
- **CR-17 (advisory, devops-engineer):** leg 6 deactivates/reactivates the
  seeded closure template without try/finally; a mid-toggle failure leaves it
  inactive for the next retry (self-recovering on the retry's own leg 6).
- **CR-12 (advisory, backend-developer, m-4564):** malformed UUID filter →
  TMF 500 fail-closed.
- **Next:** fix DEPLOY-07 (smoke WS event parsing; include DEPLOY-10 UI check),
  DEPLOY-08 (bridge recall state event routing in separate batch), and
  DEPLOY-09 (claim race 403 → 409 AlreadyClaimed); refresh tests/reviews; then
  re-dispatch deploy mode (no stack change expected) for release, seed twice
  and the 10-leg smoke gate.

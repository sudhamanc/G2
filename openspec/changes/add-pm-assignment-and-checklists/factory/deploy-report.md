# Deploy report — add-pm-assignment-and-checklists (dev)

- Stage: deploy · Agent: devops-engineer · Date: 2026-12-29
- Run: `dd5b5e53-92b9-47e7-bcec-8a99d0ba0ef3` (attempt 1)
- Checkout: branch `change/add-pm-assignment-and-checklists`, commit released
  `0d3055f6ac40e2475d1015a42b956bd82296bcf1` (`0d3055f6`, built on `6c0fa1d6`
  plus the DEP-01 fix `bc5e9ba2` and its test/review records)
- Environment: dev, account 203407759531, Region us-east-2 (CloudFront/WAF in
  us-east-1 only, as allowed by AGENTS.md §7)
- **Status: CHANGES_REQUESTED — release applied (exit 0), seed complete and
  idempotent (exit 0 twice), dev smoke gate FAILED at leg 1 (`order → queue`).**
  The failing leg is caused by the CPQ simulator's `targetUrl` pointing at the
  retired-style OrderIntakeStub after the shared smoke restore; detailed below
  as `DEPLOY-02`.

## 1. Release command and result

`node scripts/release.mjs apply --target=dev` — **exit 0**, ending
`Released 0d3055f6 to dev. Smoke test passed.`

- Built `@galaxy/studio` and `@galaxy/project-portal`, synthesized 30 stacks
  (cdk-nag clean), passed the change-set safety checks (no deletion, no
  replacement, no standing-charge resource), refreshed
  `infra/cdk-outputs.dev.json` (30 stacks) and passed the built-in
  `scripts/smoke-test.mjs`: health HTTP 200 (`status "ok"`, opaque version
  `834325fd809c9b91`), the three unauthenticated TMF 401 probes, the
  `add-intake-routing-and-agreement` checks, and the Studio/Portal hosting
  checks.
- Nothing was deleted or replaced.

### Stacks released (28 updated; `Galaxy-dev-Foundation` and
`Galaxy-dev-OrderIntakeStub` unchanged)

`Galaxy-dev-IdentityAccess` (31 changes — **includes the DEP-01 fix**),
`Galaxy-dev-ProjectManagement` (23), `Galaxy-dev-PortalEvents` (12),
`Galaxy-dev-Identity` (16), `Galaxy-dev-ComponentIdentities` (16),
`Galaxy-dev-EventHub` (23), `Galaxy-dev-IntegrationHub` (21),
`Galaxy-dev-ProductCatalog` (18), `Galaxy-dev-ServiceCatalog` (18),
`Galaxy-dev-CpqSimulator` (8), `Galaxy-dev-InventorySync` (12),
`Galaxy-dev-ProductOrdering` (16), `Galaxy-dev-ServiceOrdering` (12),
`Galaxy-dev-PartySimulator` (7), `Galaxy-dev-PartyAccount` (11),
`Galaxy-dev-ModelRegistry` (7), `Galaxy-dev-HubSeed` (4),
`Galaxy-dev-BillingBridge` (15), `Galaxy-dev-IntegrationHubStub` (5),
`Galaxy-dev-InventorySimulator` (3), `Galaxy-dev-NrmSimulator` (3),
`Galaxy-dev-Orchestration` (28), `Galaxy-dev-EmailCaptureSimulator` (3),
`Galaxy-dev-Notifications` (23), `Galaxy-dev-CosmosSimulator` (10),
`Galaxy-dev-OsoSimulator` (10), `Galaxy-dev-WebHosting` (6),
`Galaxy-dev-Baseline` (3).

`Galaxy-dev-PortalEvents` was created in the previous deploy attempt and is
now an existing stack (12 changes this run). `Galaxy-dev-ProjectManagement` and
`Galaxy-dev-Identity` migration custom resources remain `UPDATE_COMPLETE`; no
new migration bundle was introduced by this run (migrations `0029`–`0051` /
`0013`–`0014` applied in the first release and are content-triggered no-ops).
Task 11.3 remains not applicable: **no DSQL table grants applied or claimed**.

### Deployed identity-access API verification (DEP-01)

`aws apigatewayv2 get-routes --api-id 19poan7n3k --profile aws-toolkit
--region us-east-2` returns **25 route keys**, including:

- `GET /tmf-api/identityAccessManagement/v1/programAssignment`
- `POST /tmf-api/identityAccessManagement/v1/programAssignment`
- `GET /tmf-api/identityAccessManagement/v1/programAssignment/{id}`
- `DELETE /tmf-api/identityAccessManagement/v1/programAssignment/{id}`

25 route keys equal the 25 path+method pairs of
`contracts/openapi/identity-access.yaml` (17 paths).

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

## 3. Seed result — PASS, idempotent

Command (explicit URLs; defaults resolve the same from outputs):

```bash
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/seed_pm_assignment_and_checklists.py \
  --api-url https://qxxnzyqq9c.execute-api.us-east-2.amazonaws.com/tmf-api/projectManagement/v5 \
  --identity-api-url https://19poan7n3k.execute-api.us-east-2.amazonaws.com/tmf-api/identityAccessManagement/v1
```

- **First run — exit 0:**

  `seed complete: creates=2 by_kind={'roles': 0, 'users': 0, 'user_roles': 0, 'customer_assignments': 0, 'supervision': 2, 'templates': 0, 'rules': 0} deactivated=0`

  The two creates are the supervision rows `pgm-1 → pm-1` and `pgm-1 → pm-2`.
  The remaining seeded rows (users, roles, user roles, customer assignments,
  two checklist templates, three assignment rules) already existed from the
  aborted attempt-1 seed run, which had issued those creates before it hit the
  missing `/programAssignment` route.

- **Second run (idempotency) — exit 0:**

  `seed complete: creates=0 by_kind={'roles': 0, 'users': 0, 'user_roles': 0, 'customer_assignments': 0, 'supervision': 0, 'templates': 0, 'rules': 0} deactivated=0`

- Read-only verification through the admin API: 2 checklist templates, 3
  assignment rules, 2 `programAssignment` rows (the expected seeded set).

## 4. Dev smoke gate — FAILED at leg 1

Command:

```bash
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_pm_assignment_and_checklists.py
```

Result: **exit 1** —
`FAIL  smoke run completed without error — accepted CPQ order did not appear in the unassigned queue within 240 s`.
0 of 10 legs passed; legs 2–10 were not reached. The script polled
`GET /unassignedQueue?limit=100` every 5 s for 240 s and saw no new entry for
`customer-a`.

### Failing leg and root cause (`DEPLOY-02`, owner devops-engineer — `scripts/*`)

1. **CPQ simulator `targetUrl` currently points at the OrderIntakeStub.**
   `GET /_sim/cpq/config` (admin token) returns
   `"targetUrl": "https://fc5n3l2qu0.execute-api.us-east-2.amazonaws.com"`,
   which is `Galaxy-dev-OrderIntakeStub.ApiEndpoint` (not
   `Galaxy-dev-ProductOrdering.ApiEndpoint`,
   `https://2mqr2tfovf.execute-api.us-east-2.amazonaws.com`). The shared
   `scripts/smoke-test.mjs` (lines 697–699) repoints the simulator to
   ProductOrdering for its own agreement/intake checks and then **restores it
   to the OrderIntakeStub**, hard-coded, at the end of every release.
2. **The smoke leg submits to the stub.** At 20:53:35Z the smoke script set
   scenario `happy` (`PUT /_sim/cpq/scenario` → 200) and posted
   `POST /_sim/cpq/submissions` → 201. CPQ forwarded the order to
   `https://fc5n3l2qu0…/tmf-api/productOrderingManagement/v5/productOrder`
   (OrderIntakeStub's StubIntakeApiFunction logged the POST at 20:53:37Z).
   The stub records the order and does not forward it to ProductOrdering, so
   no ProductOrder exists and no order event is published.
3. **ProjectManagement's order-feed consumer never saw the order.** The
   ProjectManagementConsumerFunction has no log entry for this submission
   (it is triggered by the ProductOrder event pipeline). The only PM consumer
   activity in the window is a transient 404 party-account resolution failure
   for `cust-1` (event `87b88859…`, correlation `f61c868a…`), which is the
   shared smoke's agreement-path order for the unregistered agreement demo
   customer `cust-1`; it redelivers up to 5 times and reaches the DLQ. That is
   separate from this leg.
4. **The smoke script does not set the target.** `accept_order` in
   `scripts/smoke_pm_assignment_and_checklists.py` (task 11.7) only PUTs
   `/scenario` and POSTs `/submissions`; it never points CPQ `targetUrl` at
   the ProductOrdering endpoint from the stack outputs. As deployed after any
   `release.mjs apply`, leg 1 therefore cannot succeed.

Suggested fix (for the owning build assignment): have
`scripts/smoke_pm_assignment_and_checklists.py` temporarily set CPQ
`targetUrl` to the `Galaxy-dev-ProductOrdering.ApiEndpoint` (from outputs,
URL-guarded) before submitting and restore the prior value afterwards; also
consider `scripts/smoke-test.mjs` restoring the pre-test `targetUrl` instead
of hard-coded OrderIntakeStub. If the operator gate instead requires a
config-only repoint of CPQ to ProductOrdering before running the smoke, add
that step to `docs/runbooks/deploy-dev.md` §3u (tech-writer, advisory).

### Smoke legs

| Leg | Result |
|---|---|
| 1. order → queue | FAIL — no new `customer-a` queue entry within 240 s (CPQ targetUrl = OrderIntakeStub) |
| 2. two-claim race | SKIP (not reached) |
| 3. recall emits both events | SKIP (not reached) |
| 4. follow-ups without checklist items | SKIP (not reached) |
| 5. readiness gate | SKIP (not reached) |
| 6. closure gate order | SKIP (not reached) |
| 7. acceptance immutable | SKIP (not reached) |
| 8. overdue scoping | SKIP (not reached) |
| 9. read-only refusal | SKIP (not reached) |
| 10. AppSync own-channel / cross-user refusal | SKIP (not reached) |

Not run per deployment rules: `tests/integration/test_project_management_dev.py`
(not approved for dev), Playwright e2e against dev.

## 5. Retained resources and cost basis

All 30 `Galaxy-dev-*` stacks stay deployed; dev was left as-is after the smoke
failure. No resource was created, destroyed or replaced in this run beyond
the 28 stack updates. Resources delivered by this change (live since attempt
1):

- `Galaxy-dev-PortalEvents`: AppSync Events API (`PortalEventsApi03C62076`) +
  namespaces `/projects/{projectId}` and `/users/{userId}/followups` + 1
  AppSync API key, 1 Secrets Manager secret (placeholder), SQS bridge queue
  `galaxy-eventhub-portal-events` + DLQ, 2 component Lambdas + 1 hub
  registration Lambda and their 14-day log groups.
- Additive DSQL rows/schema and additive Cognito/Verified Permissions
  entries.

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
  (this would drop the `/programAssignment` routes) and
  `Galaxy-dev-ProjectManagement`; seed data is DSQL rows removed via the
  APIs/migrations.
- No rollback was performed; the release safety checks found no deletion or
  replacement.

## 7. Cleanup command (human-only)

```bash
node scripts/release.mjs teardown --target=dev
```

Runs only in a person's terminal (prompts for `delete dev`); it deletes every
`Galaxy-dev` stack and its data. Not run by the agent.

## 8. Required next steps

1. **Fix `DEPLOY-02` (devops-engineer, `scripts/`):** make the smoke script
   (or the shared smoke restore plus an operator repoint step) point CPQ
   `targetUrl` at `Galaxy-dev-ProductOrdering.ApiEndpoint` for leg 1, restore
   the prior value, and re-validate offline (`--self-check` + tests).
   Optionally add the CPQ repoint prerequisite to `docs/runbooks/deploy-dev.md`
   §3u (tech-writer, minor) and re-run the gate.
2. Director repeats the gates, then re-dispatches deploy mode to run
   `node scripts/release.mjs apply --target=dev` (if the fix touches infra;
   a scripts-only fix may redeploy no stacks), the seed twice (`creates=0` on
   the second run) and the 10-leg dev smoke gate.
3. Keep the dev resources; decide on cleanup only through the human-run
   teardown command above.

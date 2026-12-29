# Deploy report — add-pm-assignment-and-checklists (dev)

- Stage: deploy · Agent: devops-engineer · Date: 2026-12-29
- Run: `d7e9cb7f-86cd-4822-b504-15e6c2bcbcea` (attempt 1) · release run 3
- Checkout: branch `change/add-pm-assignment-and-checklists`, commit released
  `0bf25cd576464f04c6877b989ba1425954c2d2b7` (`0bf25cd5`, on top of
  `0d3055f6`: DEPLOY-02 smoke script fix + DEPLOY-03 runbook notes, test cycles
  6/7, review cycle 4)
- Environment: dev, account 203407759531, Region us-east-2 (CloudFront/WAF in
  us-east-1 only, as allowed by AGENTS.md §7)
- **Status: CHANGES_REQUESTED — release applied (exit 0), seed exit 0 twice
  (`creates=0`), dev smoke gate FAILED at leg 1 (`order → queue`) on a new
  blocker `DEPLOY-05` (smoke script expects a new queue entry, but the customer
  already has an active unassigned orderFeed project that the accepted order
  joins).**

Release history for this change:

| Run | Commit | Result |
|---|---|---|
| 1 (`84eba9c5`) | `6c0fa1d6` | apply 0; seed 404 on missing `/programAssignment` routes → DEP-01 fixed (`bc5e9ba2`); smoke not run |
| 2 (`dd5b5e53`) | `0d3055f6` | apply 0 (28 stacks); seed x2 idempotent; smoke leg 1 failed — CPQ targetUrl at OrderIntakeStub → DEPLOY-02 fixed (`f9a27229`) |
| 3 (`d7e9cb7f`) | `0bf25cd5` | apply 0; seed x2 `creates=0`; smoke leg 1 failed — pre-existing active orderFeed project reused → DEPLOY-05 (this report) |

## 1. Release command and result (run 3)

`node scripts/release.mjs apply --target=dev` — **exit 0**, ending
`Released 0bf25cd5 to dev. Smoke test passed.`

- Built `@galaxy/studio` and `@galaxy/project-portal`, synthesized 30 stacks
  (cdk-nag clean), passed the change-set safety checks (no deletion, no
  replacement, no standing-charge resource), refreshed
  `infra/cdk-outputs.dev.json` (30 stacks) and passed the built-in
  `scripts/smoke-test.mjs`: health HTTP 200 (`status "ok"`, opaque version
  `6b579f036b8f7188`), the three unauthenticated TMF 401 probes, the
  `add-intake-routing-and-agreement` checks (including CPQ repoint to
  ProductOrdering and restore to OrderIntakeStub), and the Studio/Portal
  hosting checks.
- Nothing was deleted or replaced; no rollout was stopped.

### Stacks changed in run 3

`apply` listed 14 candidate stacks; **2 applied changes**, 12 reported
`nothing to change`, 16 were unchanged:

- `Galaxy-dev-Baseline` — 3 changes (build-version code-asset refresh; health
  opaque version `6b579f036b8f7188`).
- `Galaxy-dev-PortalEvents` — 2 changes (template/code-asset refresh).

No resource semantics changed (the delta since run 2 is scripts/docs only); no
infra resources were created, deleted or replaced in run 3. All stacks from
runs 1–2 remain deployed (30 stacks).

### Deployed API verification (carried from run 2, stacks unchanged)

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
  Expected: the run-2 seed already created every row (supervision 2 in run 2;
  the rest in the aborted run-1 seed before the missing route).
- **Second run (idempotency) — exit 0:** identical `creates=0` for every kind.

## 4. Dev smoke gate — FAILED at leg 1 (new blocker DEPLOY-05)

Command:

```bash
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_pm_assignment_and_checklists.py
```

Output (exit 1):

```text
FAIL  smoke run completed without error — accepted CPQ order did not appear in the unassigned queue within 240 s
PASS  CPQ simulator targetUrl restored to its prior value — targetUrl=https://fc5n3l2qu0.execute-api.us-east-2.amazonaws.com
```

The DEPLOY-02 fix worked: `GET /_sim/cpq/config` (21:14:46Z) → `PUT` targetUrl =
ProductOrdering (21:14:46Z) → `PUT /scenario` (21:14:46Z) → `POST /submissions`
(21:14:47Z) → restore PUT (21:18:53Z) to the prior OrderIntakeStub URL.

### Root cause of the leg-1 failure (`DEPLOY-05`, owner devops-engineer — `scripts/*`)

1. The CPQ happy order was accepted by ProductOrdering: `POST
   /tmf-api/productOrderingManagement/v5/productOrder` at 21:14:47Z
   (correlation `a6ab0eeb…`); order id
   `625e7b7c-ce77-4eda-8a47-cf64973b5442`; read-only check returns 200,
   `state: acknowledged`, `orderClassification: transactional`, `relatedParty
   customer-a`.
2. ProjectManagement consumed the order event: `ProjectManagementConsumerFunction`
   logged `message processed`, `outcome: processed`, event_id
   `92f9e9f0-e2f1-42a2-8599-25c77bb0b7fc`, order_id `625e7b7c…`, correlation
   `a6ab0eeb…` at 21:14:50Z.
3. But the customer already has an **active `orderFeed` project**:
   `5a7fbdca-69e5-42e4-9886-c93c107a30f6` (name "Renamed by task 8.3 a4644c",
   created 2026-12-13T07:39:03Z, state active, source `orderFeed`, owner null,
   executionReadiness pending) — it is already in the unassigned queue. The
   projection's `find_or_create_orderfeed_project`
   (`services/project-management/src/project_management/repository.py:422-438`,
   `source='orderFeed' AND state='active'`) reuses the customer's existing
   active orderFeed project, so the accepted order joined it and **no new
   project/queue entry was created** (queue stayed at 16 entries, customer-a
   projects stayed at 3; no project created after 21:14Z).
4. `accept_order` in `scripts/smoke_pm_assignment_and_checklists.py` snapshots
   `before_ids` from `/unassignedQueue` and returns only a queue entry with
   `id not in before_ids` and `customerExternalId == customer-a`; with the
   existing unassigned orderFeed project reused, no new id ever appears and the
   240 s poll times out. The runbook §3u leg requires the accepted order's
   customer-a active summary-only queue entry, not a newly created id; the
   self-check fake creates a new project per `accept_order`, so the self-check
   could not catch this.

Suggested fix (for the owning build assignment): make `accept_order` accept the
customer's active `orderFeed` project whether new or pre-existing (prefer a new
queue id when one appears; otherwise resolve the existing unassigned
customer-a orderFeed project, e.g. via `customerProject?customerExternalId=
customer-a` filtering `source=orderFeed`, `state=active`, `ownerUserId=null`,
and confirming it is in the summary-only queue). Keep the proof that the order
reached ProductOrdering (e.g. inspect the CPQ submission `status == completed`
and `orderId`, and read `productOrder/{orderId}` 200). Model the in-memory fake
on the same find-or-create semantics. Alternatively document a fresh-dev
precondition, but the gate should be re-runnable after a partial run.

### Smoke legs

| Leg | Result |
|---|---|
| 1. order → queue | FAIL — no new `customer-a` queue entry within 240 s; existing active orderFeed project `5a7fbdca…` reused (DEPLOY-05) |
| 2. two-claim race | SKIP (not reached) |
| 3. recall emits both events | SKIP (not reached) |
| 4. follow-ups without checklist items | SKIP (not reached) |
| 5. readiness gate | SKIP (not reached) |
| 6. closure gate order | SKIP (not reached) |
| 7. acceptance immutable | SKIP (not reached) |
| 8. overdue scoping | SKIP (not reached) |
| 9. read-only refusal | SKIP (not reached) |
| 10. AppSync own-channel / cross-user refusal | SKIP (not reached) |

Cleanup check: `PASS CPQ simulator targetUrl restored to its prior value —
targetUrl=https://fc5n3l2qu0.execute-api.us-east-2.amazonaws.com`.

Not run per deployment rules: `tests/integration/test_project_management_dev.py`
(not approved for dev), Playwright e2e against dev.

## 5. Retained resources and cost basis

All 30 `Galaxy-dev-*` stacks stay deployed; dev left as-is after the smoke
failure. No new resources were created in run 3. Resources delivered by this
change (live since run 1):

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
  and `Galaxy-dev-ProjectManagement`; seed data is DSQL rows removed via the
  APIs/migrations.
- No rollback was performed; all release safety checks found no deletion or
  replacement.

## 7. Cleanup command (human-only)

```bash
node scripts/release.mjs teardown --target=dev
```

Runs only in a person's terminal (prompts for `delete dev`); it deletes every
`Galaxy-dev` stack and its data. Not run by the agent.

## 8. Residuals and required next steps

- **Residual DEPLOY-04 (minor, devops-engineer):** the shared agreement-path
  smoke still creates an order for `cust-1` (not registered in party-account),
  which ProjectManagement now consumes and fails resolution 404 (redelivery to
  DLQ after 5) — operational noise only, not a gate failure.
- **Residual CR-13 (advisory, devops-engineer):** `--self-check` covers the
  success-path repoint/restore only; restore-on-leg-failure is implemented in
  `run_smoke` `finally` and was verified by an in-process probe in code review,
  but is not pinned by an automated self-check assertion.
- **Next:** fix `DEPLOY-05` in `scripts/smoke_pm_assignment_and_checklists.py`
  (accept the existing active unassigned `orderFeed` project for customer-a when
  no new queue entry is created, keeping the ProductOrdering acceptance proof),
  run the self-check and lint/typecheck gates, then re-dispatch deploy mode to
  run release (no stack change expected), seed twice and the full 10-leg smoke
  gate. Or the director decides whether a fresh dev precondition is preferred
  (human-only teardown).

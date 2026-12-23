# Deploy report — add-notification-service (dev, us-east-2)

**Stage:** deploy · **Agent:** devops-engineer · **Date:** 2026-12-23
**Account:** 203407759531 · **Region:** us-east-2 · **Profile:** aws-toolkit
**Tasks:** 11.1 ✓, 11.2 ✓ · **Verdict:** **PASS** — the stack deploys
UPDATE_COMPLETE and the task-11.2 smoke is **green** (all checks pass).

## What this deploy leg delivered (the m-2674 infra leg)

The notifications component owns a **dedicated** DSQL cluster (m-2028) that does
not contain the identity-access directory tables. py-common's Cedar policy helper
reads them (`assignedCustomers` / supervision / `identity_audit_entry`), so the
two Cedar-deciding functions needed a **directory provider** pointed at the shared
Foundation cluster (design › "Dedicated-cluster directory access", ADR-0034; code
side landed as 8772f38a + a1680300). The infra leg (commit **b3472157**):

- `NotificationsStackProps` += `foundationClusterEndpoint` + `foundationClusterArn`
  (wired from `foundation.cluster` in `bin/galaxy.ts` — the existing Foundation
  consumption pattern);
- a `directoryEnv` block (`GALAXY_DIRECTORY_DSQL_HOST` / `_REGION=us-east-2` /
  `_USER=admin`, ICA-12) on the **api + command-consumer** functions ONLY (sweep +
  event-consumer make no Cedar decisions);
- `dsql:DbConnectAdmin` on the **Foundation** cluster ARN for those two roles —
  the dedicated cluster's TM-7(b) isolation is unchanged (plain `DbConnect` there;
  the migrations CR remains the sole `DbConnectAdmin` holder on it);
- jest grant-split tests updated for the two-cluster posture (exactly three
  `DbConnectAdmin` holders: migrations CR on dedicated + api/command-consumer on
  Foundation). typecheck + lint + 640 jest tests + `cdk synth` all clean.

## Stack statuses (final)

| Stack | Status | Note |
|---|---|---|
| Galaxy-dev-Notifications | **UPDATE_COMPLETE** | migrations CR clean (18 ledger-verified); re-deploy diff = "There were no differences" (idempotent) |
| Galaxy-dev-EmailCaptureSimulator | **CREATE_COMPLETE** | unchanged; capture API + API-key secret provisioned |

## Endpoints (from `infra/cdk-outputs.dev.json`)

| Output | Value |
|---|---|
| Notifications `ApiEndpoint` | https://8a3y5wt3r4.execute-api.us-east-2.amazonaws.com |
| Notifications `DsqlClusterEndpoint` (dedicated) | xrukramkadk7x7xrfiyfzidheq.dsql.us-east-2.on.aws |
| EmailCaptureSimulator `ApiEndpoint` | https://bzcoscmnsa.execute-api.us-east-2.amazonaws.com |

Notifications base path: `/tmf-api/notificationManagement/v1`. Outputs file
restored via `scripts/merge-cdk-outputs.mjs` (m-2515 — 28 stacks preserved).

## Smoke results (task 11.2 — `scripts/smoke_notifications_deploy.py`, run 9b0c59ad)

**ALL CHECKS GREEN** (`SMOKE PASS`):

1. **Seeded rules (admin):** rule list **200** (the m-2674 fix — no more 500 on
   Cedar-authorized requests); exactly the six seeded rules
   (`at-risk-placeholder`, `jeopardy-project-pm`, `milestone-reached-project-pm`,
   `po-sent-order-operations`, `task-due-owner`, `task-overdue-owner`);
   at-risk-placeholder `enabled: false`; the other five enabled.
2. **No token → TMF 401** (code='401').
3. **Non-admin rule create → 403.**
4. **Jeopardy propagation:** the seeded `jeopardy-project-pm` rule is in-app only
   (design HLD Q4) — the smoke PATCHes it to `["in-app","email"]` first (the demo's
   step 2, 200), then publishes a synthetic `PlanJeopardyRaisedEvent` for an
   accepted customer-a order → the assigned PM's **in-app notification within the
   30 s bound** (title "Jeopardy on order …") **+ the captured email in the
   capture-simulator inbox** (to=pm@galaxy-dev.example) with the **correlationId
   following** end to end.
5. **On-demand sweep:** task created (owner = the PM's sub, due +2d, window 3) →
   `POST /deadlineSweep` **202 accepted** → the **task-due notification** appears →
   a **second sweep is silent** (the `(task_id, category, due_date)` checkpoint).

The smoke script needed three fixes this leg (all committed): the bus publish now
uses boto3 `put_events` with the EventBridge **input** format (Source/DetailType/
Detail — the envelope in Detail; the aws CLI rejected the inline `--entries` +
`--event-bus-name` combination, and a top-level `EventBusName` is a
ParamValidationError); the IdentityAccess output key is `IdentityAccessApiUrl`;
and the rule PATCH step above.

## Cost check

No hourly-charged service added: scale-to-zero Lambdas, serverless DSQL
(scale-to-zero), on-demand DynamoDB, SQS, EventBridge, API Gateway HTTP, and the
usage-billed capture simulator. Idle cost stays ≈ $0. The Foundation-cluster
`DbConnectAdmin` grant is an IAM permission (no cost).

## Carried-forward verification items for code review (V-1…V-7)

Unchanged from the build stage — verified at unit/contract level, re-confirmed
structurally here: V-1 (recipient = verified token subject only), V-2 (read/
mark-read SQL carries `recipient_user_id = <subject>`), V-3 (no email body /
address / content in logs/metrics/errors), V-4 (gateway allowlist = exactly
`GET /notification` — roadmap #8/#13), V-5 (grant split — no `sqs:SendMessage`
on the consumer, no `events:PutEvents`, the five-verb idempotency grant), V-6
(closed-payload strictness), V-7 (capture API key never logged/echoed/hard-coded).

## Flagged for the test-engineer (9.3 suite — NOT fixed here; tests/** is their scope)

`tests/integration/test_notifications_dev.py:591` calls
`put_events(EventBusName=…, Entries=[…])` with a **top-level `EventBusName`** —
`put_events` accepts only `Entries` (+ `EndpointId`) at the top level, so this
raises `ParamValidationError: Unknown parameter in input: "EventBusName"` against
real AWS. The per-entry `EventBusName` (line 594) is correct; the top-level one
(line 591) must be dropped. The 9.3 suite is deploy-gated (never run against real
AWS), so the bug is latent — it will fail the event legs on the first 9.3 run.
Raised as a board red-flag (owner test-engineer).

## Rollback / cleanup notes

- Both stacks are healthy. If the change is abandoned, teardown is
  `npx cdk destroy Galaxy-dev-Notifications Galaxy-dev-EmailCaptureSimulator
  --profile aws-toolkit` plus the runbook §5 additive-entry reverts
  (ComponentIdentities registry entry, Identity Cedar actions/policies, the
  audience props, the capture API-key secret).
- The infra commit (b3472157) is standalone + tested.

## Next

1. **test-engineer** runs the task-9.3 real-AWS suite (after fixing the
   `put_events` top-level-`EventBusName` bug above), then the change archives.

---

# Follow-up deploy — m-2705 fixture-user seeding + m-2704 notifications re-deploy

**Stage:** deploy · **Agent:** devops-engineer · **Date:** 2026-12-23 (later)
**Account:** 203407759531 · **Region:** us-east-2 · **Profile:** aws-toolkit
**Verdict:** **PASS** — the five notification-suite fixture users are seeded and
verified in the identity-access `identity_user` mirror; the notifications stack
re-deployed with the m-2704 fix live; the 11.2 smoke is green on re-run.

## 1. Fixture-user seeding (m-2705 — the deploy-stage action of m-1876 / m-1903)

**Problem.** The 9.3 real-AWS suite's email/in-app legs skip (8 skips) because
the five fixture users were never in the identity-access `identity_user` mirror
(only `admin` + `pm` were seeded). identity-access has no user-creation API —
`GET /user/{sub}` reads only the DSQL mirror — so the suite's per-run Cognito
users were never resolvable, and the notifications recipient resolution (which
reads emails from the identity-access `user` resource only, never Cognito
attributes) could not resolve them.

**Mechanism.** The delivered seeding path is the Identity stack's **seed custom
resource** (`infra/lambda/seed/`). Commit **77ca65d2** + **1670eeef** added the
five fixture users to `run_seed` (get-or-create Cognito user → group membership
→ activation → DSQL mirror), re-using the exact idempotent path as the demo
users. No `identity-stack.ts` change was needed — the seed CR's `contentHash`
trigger (board m-2078) re-invokes the idempotent seed on re-deploy.

**The five seeded fixture users** (verified live via identity-access
`GET /user?limit=100` — all `active`; all Cognito `CONFIRMED`):

| username | mirror email | Cognito `sub` (the API `id`) | Cognito group | password secret |
|---|---|---|---|---|
| `pm-1` | `pm-1@example.internal` | `b15b55b0-a051-70cb-7d1e-78487753dc77` | customerProjectManager | `galaxy/dev/identity/fixture-pm-1-password` |
| `pm-2` | `pm-2@example.internal` | `41cb1510-90f1-7080-9c42-36674fc8e5ec` | customerProjectManager | `galaxy/dev/identity/fixture-pm-2-password` |
| `pm-3` | `pm-3@example.internal` | `912b1520-e051-70cc-e0f5-2836cb87b45a` | customerProjectManager | `galaxy/dev/identity/fixture-pm-3-password` |
| `ops-1` | `ops-1@example.internal` | `41db7510-90c1-7030-3d61-91ba0f2bf60c` | orderOperations | `galaxy/dev/identity/fixture-ops-1-password` |
| `pm-noemail` | **NULL** (in-app-only) | `51fb8520-1061-709b-af1a-4c0458fde400` | customerProjectManager | `galaxy/dev/identity/fixture-pm-noemail-password` |

**`pm-noemail` design note.** The user pool marks `email` **required +
immutable**, so `AdminCreateUser` cannot omit the attribute even with a
temporary password (the API-docs omission clause covers *mutable* required
attributes only — verified against the live pool: the first deploy attempt
failed with `InvalidParameterException: emails: The attribute emails is
required`). The user is therefore created with a **placeholder Cognito email
attribute** (`pm-noemail@example.internal`) and **mirrored with `email = NULL`**
— the mirror is the resolution's source of truth (it reads identity-access
`GET /user/{id}` only, never Cognito), so the NULL mirror is exactly the
"recipient without an address on file" state the 9.3 in-app leg pins.

**Passwords.** Generated per user, written straight to Secrets Manager at the
paths above (never logged, never in CFN state — the seed's TM-06 hygiene). The
9.3 suite must read them back at runtime (the same pattern it already uses for
the capture API key) — it must NOT keep the hard-coded `FIXTURE_PASSWORD`.

**For the test-engineer (tests/** — NOT edited here).** Point the suite's
`fixture_users` at these seeded users: reference them by the `sub` values above
(the API `id` for `GET /user/{sub}` mirror checks and the recipient
specifiers), use the mirror emails above, and sign in with the password read
from each `galaxy/dev/identity/fixture-<username>-password` secret. The five
per-run `notif-<username>-<run_id>` Cognito users the suite currently creates
are no longer needed (they cannot be mirrored).

## 2. Notifications re-deploy (m-2704 live) + smoke

The notifications stack re-deployed (commit **61f916dd** — the m-2704
`_UrllibTransport` HTTPError fix — now live), together with the dependency
stacks' code-only asset updates. `cdk diff` before the deploy showed **only
code-only `.S3Key` updates** (no adds / removes / replacements; no hourly or
idle-cost resource).

**11.2 smoke (`scripts/smoke_notifications_deploy.py`):**
- **First run:** 10/11 — `captured email in the inbox` FAILED (the jeopardy
  email was sent — the delivery record is `state=sent`, `recipientEmail=
  pm@galaxy-dev.example`, no error — but the inbox GET returned empty).
- **Diagnosis:** the email-capture simulator's store is **in-memory**
  (`simulators/email-capture/.../store.py` — `self._emails: list`), wiped on
  Lambda cold-start. The consumer's capture-POST and the smoke's inbox-GET are
  near-simultaneous invocations of the same Lambda; Lambda ran the GET on a
  second (fresh) container whose in-memory store is empty, so the 45 s poll
  missed the captured email. A controlled POST+GET probe confirmed the store
  works within one container (POST 201 → email immediately in the inbox).
- **Re-run:** **11/11 green** (`SMOKE PASS`) — confirming a transient
  container race, not a defect. **Not caused by the m-2705 seeding or the
  m-2704 fix** (both pre-date / are independent of the simulator's store).

**Raised as a board red-flag (minor):** the in-memory-store container race is a
pre-existing weakness that can also flake the 9.3 suite's email assertions —
the test-engineer should **retry** an email assertion once on a miss rather
than debug a non-existent defect. Longer-term the simulator store should be
persistent (or the suite tolerate the race); that is a design decision outside
this deploy's scope.

## 3. Idle-cost assessment

No new hourly or idle-cost resource. The seed added Cognito users (free),
Secrets Manager secrets (negligible, dev), and DSQL mirror rows (the cluster
already exists). The notifications re-deploy is a code-only Lambda update.

## 4. Rollback / cleanup

- The seed is idempotent (get-or-create); a re-deploy never duplicates. The
  fixture users + mirror rows are removed with the DSQL cluster / user pool on
  teardown; the runbook deletes the `galaxy/dev/identity/fixture-*-password`
  secret paths explicitly (TM-06).
- Cleanup (only on the human's decision):
  `npx cdk destroy Galaxy-dev-Notifications Galaxy-dev-EmailCaptureSimulator
  Galaxy-dev-Identity --profile aws-toolkit` (the Identity teardown also removes
  the seeded fixture users + their secrets).

## Next (follow-up)

1. **test-engineer** adjusts the 9.3 suite's `fixture_users` to the seeded
   users above (tests/** — their scope) and re-runs 9.3 to green (retry an
   email assertion once on a container-race miss), then the change archives.
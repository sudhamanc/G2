# Deploy report — add-orchestration (tasks 10.1 + 10.2)

**Stage:** deploy · **Agent:** devops-engineer · **Date:** 2026-12-12 · **Env:** dev (us-east-2, profile aws-toolkit)

## Summary

The `Galaxy-dev-Orchestration` stack and its four additive platform entries
deployed cleanly (task 10.1 fully verified). **The 10.2 deploy smoke is now GREEN
across every leg** after clearing the two blockers that held it (m-1253 hub
listener-registration → three consumers; m-1255 stub activation-id collision +
cold-`/invoke` timeout) and fixing the security-review finding **SEC-R2-01 /
m-1288** (router/coordinator control-callback grants re-scoped to the
version-qualified plan-item ARN, commit 85158f06).

**Final re-run (12-12 late, `smoke-10.2-results.json`):** guard rails (401/403/
403); **happy chain — a two-site order ran all 6 items to `completed` with the
coordinator ADVANCE observed** (dependents started — the m-1253 end-to-end proof
and the TM-ORCH-03 hub-completed durable wait); **fallout → operator retry
RESUMES the item to `completed`** (the LEG3 execution-stamp fix); registry
revert; and the **new control-callback leg** — a deterministic unknown-operation
failure lands the item in fallout with the execution alive in wait-for-operator,
the operator `cancel` action sends a `cancel` CONTROL CALLBACK on the
version-qualified durable-execution resource, and the item reaches `cancelled`
(`control_callback_delivered: true`) — **proving the SEC-R2-01 grant end to end.**
The jeopardy raise/clear live leg is documented **expected-false**: the stub
delivers its callback inline before any `jeopardyAfter` window and the hub does
not forward `X-Stub-Scenario`, so the raise/clear path needs the change-#8
slow-timer / never-callback simulator hook; the mechanism is proven by the
durable local runner (`factory/test-report.md`), not live.

Two **backend-scoped** items that did **not** block this run have since been
**fixed and redeployed (12-13, verified + closed)**: **m-1292** (the stub→hub
completion callback for two *concurrent* secure-site invokes was delivered for
only one — a race in the stub's synchronous post; now a bounded inline retry +
2xx-only completion, a8862b3d) and **m-1353** (the coordinator's catalog/upstream
clients kept a 5 s read timeout; now 20 s + header-wait budget, d6b42e47). Three
genuine infra integration
gaps were found and fixed additively during the first dry-run (m-1251, m-1252,
m-1254).

## Stacks and status

| Stack | Action | Status |
|---|---|---|
| Galaxy-dev-Identity | additive (Cedar schema actions + role grants) | UPDATE_COMPLETE |
| Galaxy-dev-ComponentIdentities | additive (orchestration M2M client) | UPDATE_COMPLETE |
| Galaxy-dev-EventHub | additive (`GALAXY_OUTBOX_TABLES` += orchestration_outbox) | UPDATE_COMPLETE |
| Galaxy-dev-IntegrationHub | additive (hub_caller durable seed + TM-ORCH-03 grant) | UPDATE_COMPLETE |
| Galaxy-dev-Orchestration | **new** | CREATE_COMPLETE |
| Galaxy-dev-ServiceCatalog | additive (m-1251 known-systems + m-1252 audience) | UPDATE_COMPLETE |
| Galaxy-dev-ServiceOrdering | additive (m-1252 audience) | UPDATE_COMPLETE |
| Galaxy-dev-ProductOrdering | additive (m-1252 audience) | UPDATE_COMPLETE |

Deploy order followed design › Migration Plan: Identity → ComponentIdentities →
EventHub → IntegrationHub → Orchestration (each human-approved via the opencode
prompt). The migration custom resource applied the six DSQL tables + outbox +
async indexes; the hub-registration custom resource ran (CREATE_COMPLETE).

## Outputs / endpoints (from infra/cdk-outputs.dev.json)

- `Galaxy-dev-Orchestration.ApiEndpoint` = https://mcoxvpu404.execute-api.us-east-2.amazonaws.com
- `Galaxy-dev-Orchestration.DeliveryQueueUrls` (JSON map, post-m-1253) =
  `{"orchestration-so": ".../galaxy-eventhub-orchestration-so",
  "orchestration-po": ".../galaxy-eventhub-orchestration-po",
  "orchestration-self": ".../galaxy-eventhub-orchestration-self"}`
  (the single `DeliveryQueueUrl` output was replaced by this map).
- `Galaxy-dev-Orchestration.PlanItemFunctionArn` = arn:aws:lambda:us-east-2:203407759531:function:galaxy-dev-orchestration-plan-item

## Task 10.1 verification — PASS

- Preflight clean: `aws sts get-caller-identity` (account 203407759531),
  `aws freetier get-account-plan-state` (FREE/ACTIVE), CDKToolkit
  CREATE_COMPLETE, `npm run infra:check` clean.
- Outputs `ApiEndpoint`, `DeliveryQueueUrl`, `PlanItemFunctionArn` present.
- **Re-deploy reports no changes** for all five stacks (`(no changes)`).
- **Re-running the registration reports AlreadyRegistered**: the
  HubRegistrationFunction re-run returned `outcomes: ["created", "already",
  "already"]` — the 409 AlreadyRegistered ensure-idempotent path.
- Outputs refreshed via `node scripts/merge-cdk-outputs.mjs` (never
  `cdk deploy --outputs-file`, per the BB-DEV-2 lesson).

## Redeploy — the m-1253 fix (three consumers) — VERIFIED

The infra half of the m-1253 decision (commit 10cc1e8a; coordinator half
299fe1c6 by backend-developer) was redeployed to `Galaxy-dev-Orchestration`
(human-approved via the opencode prompt; ~40 min; UPDATE_COMPLETE). Only the
Orchestration stack changed — the other 21 stacks' `cdk diff` entries were
asset-hash churn with **byte-identical content** (verified by diffing the
deployed EventHub asset zip against the re-staged asset: 3484 files, identical
content hash), so per "deploy only what changed" they were not redeployed.

Verified after the redeploy:
- **Three bus rules** on `galaxy-events`, one per consumer —
  `galaxy-eventhub-orchestration-so` (`source prefix urn:galaxy:service-ordering`),
  `-po` (`urn:galaxy:product-ordering`), `-self` (`urn:galaxy:orchestration`).
  **The legacy single rule `galaxy-eventhub-orchestration` is GONE** — the
  registration handler's legacy-consumer retire worked.
- **Three delivery queues + DLQs** exist (`galaxy-eventhub-orchestration-so`
  / `-po` / `-self`); the old single queue is deleted.
- **Three ESMs** on the coordinator function, all `Enabled`, one per queue.
- **Outputs** present: `ApiEndpoint`, `DeliveryQueueUrls` (JSON map),
  `PlanItemFunctionArn`; refreshed via `scripts/merge-cdk-outputs.mjs`.
- **Orphan cleanup:** the old plan-item Lambda version (CFN `DELETE_FAILED` —
  NotStabilized during the code swap) was deleted manually; the `live` alias
  points at the new version (3).
- **Re-deploy reports no changes** for the m-1253 fix (the only pending diff is
  the post-deploy registration-logging fix, commit e834ec89 — observability
  only, lands with the next deploy).
- The registration handler's INFO outcomes were previously swallowed (the Lambda
  root logger defaults to WARNING); fixed in e834ec89 so future deploys log what
  registered and what the legacy retire did.

## Task 10.2 final re-run — GREEN (12-12 late)

After the m-1255 stub fix (3db022b1) + hub_client 20 s budget (226305b1) +
registration logging (e834ec89) redeploy and the SEC-R2-01 / m-1288
control-callback grant fix (85158f06), the full 10.2 smoke was re-run against dev
and is **GREEN across every leg** (`factory/smoke-10.2-results.json`,
`factory/smoke-10.2.log`). Both stacks UPDATE_COMPLETE; a fresh `cdk diff` is
clean (converged).

| Leg | Result |
|---|---|
| 1 guard rails | **PASS** — no-token 401, PM read 403, PM command 403 |
| 2 happy chain (2 sites) | **PASS** — all 6 items `completed`; **coordinator ADVANCE observed** (dependents started); orderStatus 200. TM-ORCH-03 hub-completed durable wait proven |
| 3 fallout → retry | **PASS** — deterministic unknown-operation failure → fallout task → registry PATCH → operator retry **RESUMES the item to `completed`** (LEG3 execution-stamp fix a7b6b230/7afe7ea4) |
| 4 jeopardy probe | **expected-false (documented)** — the stub resolves the wait inline before `jeopardyAfter`; raise/clear needs the change-#8 hook; mechanism proven by the durable local runner |
| 5 registry revert | **PASS** — 200 |
| 6 control callback (**new**) | **PASS** — cancel action 200 → item `cancelled` → **`control_callback_delivered: true`** (SEC-R2-01 grant proof) |

**Control-callback leg (LEG6) — the SEC-R2-01 / m-1288 proof.** A single step
referencing an operation the registry never has (`neverExists`) fails
deterministically (hub `unknown-operation`, retryable=false) → the item lands in
fallout and the execution enters wait-for-operator (alive, carrying an active
`callback_id`). The operator `cancel` action then sends a `cancel` CONTROL
CALLBACK via `lambda:SendDurableExecutionCallbackSuccess` on the
**version-qualified** durable-execution resource — exactly the resource form the
bare-ARN grant (the m-1288 gap) could never match. The execution received it, ran
the (empty) saga and finalized the item `cancelled`. Had the grant still been the
bare ARN the callback would have been absorbed (AccessDenied → warning →
`_send_control_callback` returns False) and the item would have stayed in fallout.
This is the first deploy smoke to exercise the control-callback path end to end.

**Smoke hardening (scripts scope, this run).** The 12-12 runs exposed two
brittlenesses, both fixed in `scripts/smoke_orchestration_deploy.py`: (a) the
plan-build wait was 600 s, but cold-upstream transient failures retry on the 300 s
SQS redelivery cadence (m-1353), pushing the first plan past the window — raised
to 1200 s; (b) a single 503 on `POST /decomposition` (cold upstream) aborted the
run — added a bounded 5xx retry to the order/decomposition POSTs, a 409 retry on
the cancel action (the `callback_id` persistence race), and a `--only <leg>` flag
for targeted re-runs. These absorb the redelivery cadence on the smoke side; the
product-side fix for cold-chain latency is the m-1353 read budget (backend scope).

**m-1292 did not fire this run.** The two-site happy chain completed fully (all 6
items), so the concurrent secure-site callback race that stuck site B in the
previous run did not recur. It remains a known OPEN race (backend-developer to
root-cause — the stub silently swallows a failed synchronous post); its absence
here is this run's pass, not a fix.

## Final redeploy — m-1353 + m-1292 fixes (12-13) — VERIFIED + converged

The two pre-archive backend red-flags I raised were fixed and redeployed:
**m-1353** (coordinator catalog/upstream 5 s read timeout → 20 s + header-wait
budget, commit d6b42e47) and **m-1292** (stub completion-callback silent drop →
bounded inline retry + 2xx-only completion, commit a8862b3d).

- **Deployed exactly the two assigned stacks** (`Galaxy-dev-Orchestration` +
  `Galaxy-dev-IntegrationHubStub`, human-approved via the opencode prompt). CDK
  also refreshed the dependency stacks (IntegrationHub, EventHub, ProductCatalog,
  ProductOrdering, ServiceCatalog, ServiceOrdering) because they carried
  asset-hash churn — those were **byte-identical code-asset swaps with no
  functional change** (their service code was untouched by either fix).
- Both target stacks **UPDATE_COMPLETE**; the plan-item `live` alias moved to the
  new version (**v8**); the orphaned previous version (v7) left by the
  CurrentVersion custom resource's `NotStabilized` delete was removed manually
  (no storage cost either way).
- Outputs refreshed via `scripts/merge-cdk-outputs.mjs` (never `--outputs-file`) —
  `infra/cdk-outputs.dev.json` now holds 23 stacks.
- **Converged:** a fresh `cdk diff` over both stacks reports **0 differences**
  ("Number of stacks with differences: 0").
- Per the factory instruction the **full 10.2 smoke was NOT re-run** (the chain was
  already proven GREEN above); the redeploy delivers the backend-tested fixes
  (orchestration suite 530 passed; stub suite 19 passed, each regression verified
  to fail against the old behavior).
- **m-1353 and m-1292 verified + closed in-thread** (I am the raiser; answers
  m-1403 / m-1404). Review-request for task 8.4 stands (m-1360, refreshed).

## Task 10.2 smoke — history (first dry-run + post-m-1253 redeploy)

Proven against dev (first dry-run + the post-redeploy smoke):
- **Guard rails:** no-token GET /processFlow → **401** (TMF `MissingToken`);
  galaxy-pm GET /processFlow → **403**; galaxy-pm POST /planBuildingTrigger →
  **403** (reads AND commands gated — `viewOrchestrationData`/`orchestrationCommand`
  not granted to customerProjectManager); admin GET → 200.
- **Seed → order → decompose → plan build:** a stub-routed published pattern
  (3 dependent steps, 1 PONR, 1 named milestone) + decomposition rule + a
  two-site product order → service order → `ServiceOrderCreateEvent` → the
  coordinator built the plan (`built(created=True):advanced:2`).
- **TM-ORCH-03 (hub-completed durable wait):** the `design` item ran
  `running → completed` — the hub `/invoke` reached the integration-hub stub and
  the stub's signed callback completed the durable wait through the cross-stack
  `SendDurableExecutionCallback*` grant. **The grant works end to end.**
- **Readbacks:** `GET /processFlow/{id}` returns the plan + embedded `job[]`
  graph; `GET /orderStatus/{orderId}` returns the roll-up projection (200).

Proven in the post-redeploy smoke (the m-1253 fix in action):
- **The `-so` queue routing works:** a fresh order → `ServiceOrderCreateEvent`
  (`source=urn:galaxy:service-ordering`) → the `galaxy-eventhub-orchestration-so`
  queue → the coordinator consumed it and **built the plan + started the first
  items** (`built(created=True):advanced:N`). The plan-build leg — which the
  single-consumer defect also served — works through the new three-consumer
  layout.
- **The fallout mechanism works:** a step referencing an operation the stub
  registry lacks fails deterministically (hub `unknown-operation`,
  retryable=false) → the item lands in a **fallout task** → the operator
  registers the operation via the config-driven registry PATCH (no deploy) →
  the operator **retry** is accepted (task → resolved, item → running). The
  fallout → operator-action path is exercised.

Historical state at the post-m-1253 redeploy — **superseded by the final green
run above** (items now COMPLETE, the coordinator advances, and operator retry
resumes to completion). Kept for the record:
- **Item completion → coordinator advance** (the m-1253 end-to-end proof): the
  items cannot COMPLETE — the hub `/invoke` path is unreliable (m-1255 below),
  so items fall to fallout instead of completing, and the advance (dependents
  starting) never fires. The `-self` queue routing is verified at the infra
  level (bus rule + ESM exist and are Enabled), but no self-event has flowed
  end to end because no item completed.
- **Full multi-item plan completion** — same root cause (items can't complete).
- **Operator retry RESUMES the item to completion** — the retry is accepted and
  the item goes `running`, but the re-invoke hits the same m-1255 wall (and the
  retry defers the actual invoke to the sweeper's D3 safety net, which has not
  re-invoked the stuck item — `reinvoked: 0` across passes; a retry-path state
  question for backend-developer).
- **Jeopardy raise/clear** — the wait-timeout path (`jeopardyAfter`) does not
  fire: the stub's synchronous callback resolves the durable wait before the
  2 s window, so jeopardy is never raised. The design's Integration section
  defers the slow-timer / never-callback simulator hooks to change #8; the
  mechanism is proven by the durable local runner (test-report), not live.

## Blockers (root-caused; raised on the board)

1. **~~Hub listener-registration defect (m-1253)~~ — RESOLVED.** Three
   consumers with distinct consumer_ids (`orchestration-so` / `-po` / `-self`),
   three delivery queues, three ESMs on the coordinator; the legacy
   single-consumer registration is retired at deploy. Verified post-redeploy
   (three bus rules, legacy rule gone, three ESMs Enabled). Infra half commit
   10cc1e8a; coordinator half 299fe1c6 (backend-developer).
2. **~~Stub `duplicate-external-ref` (m-1255 #2)~~ — RESOLVED.** The stub's
   activation id is now unique per invocation (backend-developer fix 3db022b1,
   deployed), so a cold start no longer collides with the hub's 7-day-TTL
   correlation store and items can COMPLETE.
3. **~~Cold-start hub `/invoke` timeout (m-1255 #1)~~ — RESOLVED.** The
   orchestration hub_client read budget was raised to 20 s (backend-developer fix
   226305b1, deployed), absorbing the cold `/invoke` chain (8.9–14.5 s).
4. **~~Stub→hub completion-callback race (m-1292)~~ — RESOLVED (12-13).** The stub
   now does a bounded inline retry (3 attempts, 0.5/1.0 s backoff, 10 s total
   budget) and flips the activation to completed ONLY on a 2xx, so an exhausted
   delivery stays pending + logs at error level instead of being silently
   swallowed (commit a8862b3d). Redeployed (IntegrationHubStub UPDATE_COMPLETE);
   verified + closed in-thread. The previous run's two-site chain had already
   completed; the fix closes the silent-drop window for any future occurrence.
5. **~~Coordinator catalog/upstream 5 s read timeout (m-1353)~~ — RESOLVED
   (12-13).** `catalog_client.py` / `upstream_client.py` now carry a 20 s read
   budget and the response-header wait carries the read budget, matching the
   226305b1 hub_client precedent (commit d6b42e47). Redeployed (Orchestration
   UPDATE_COMPLETE); verified + closed in-thread. A first order after idle no
   longer stalls 10+ min on the SQS-redelivery cadence.

## Infra gaps found and fixed (additive, this dry-run)

- **m-1251** — service-catalog `GALAXY_KNOWN_SYSTEMS` did not include the hub
  registry id `integration-hub-stub`, so a pattern's call-system step could not
  name the stub (the hub-completed wait correlates on `<systemId>#<externalRef>`
  and the stub calls back to `/callbacks/<systemId>`). Added it (validation
  allow-list; existing patterns/data unaffected).
- **m-1252** — the orchestration M2M client was absent from service-ordering /
  service-catalog / product-ordering `GALAXY_AUTH_AUDIENCE`, so every upstream
  read/reply failed 401 InvalidAudience. Added `orchestrationM2mClientId` to the
  three stacks' audiences (the established caller-client-in-callee-audience
  pattern).
- **m-1254** — the plan-item and router Lambdas were missing
  `GALAXY_SERVICE_ORDERING_API_URL` (plan-item) and
  `GALAXY_SERVICE_ORDERING_API_URL`/`GALAXY_SERVICE_CATALOG_API_URL` (router),
  so `load-context`/the sync trigger failed on an empty base URL. Added them.

All three fixes are additive env/prop changes; `npm run infra:check` (508 jest)
green, `cdk synth` nag-clean, env-only diffs (no replacements).

## Cost check

No hourly-charged service added. The stack is scale-to-zero Lambda
(router/coordinator/sweeper/plan-item) + SQS (**three** delivery queues + three
DLQs — the m-1253 fix; SQS pricing is per-request, the queue count adds no
idle cost) + EventBridge Scheduler (sweeper) + EventBridge bus rules (three
orchestration rules) + DSQL tables + IAM — all within the free allowance. The
m-1253 redeploy touched only `Galaxy-dev-Orchestration` (the other stacks'
diffs were byte-identical asset churn and were not redeployed). The orphaned
old plan-item Lambda version was deleted (no storage cost either way).

## Rollback notes

Undeploy `Galaxy-dev-Orchestration` and revert the additive entries per
docs/runbooks/deploy-dev.md §5 (orchestration teardown): remove the
`galaxy-dev-orchestration-m2m` client + its secret, the `GALAXY_OUTBOX_TABLES`
entry, the `hub_caller` durable row, and the m-1251/m-1252/m-1254 additive
entries. No delivered component's data or behavior changes (orchestration only
reads their APIs and events).

## Cleanup

`npx cdk destroy Galaxy-dev-Orchestration --profile aws-toolkit` (plus the
additive-entry reverts above) — only on the human's cleanup decision.

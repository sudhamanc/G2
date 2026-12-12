# Deploy report — add-orchestration (tasks 10.1 + 10.2)

**Stage:** deploy · **Agent:** devops-engineer · **Date:** 2026-12-12 · **Env:** dev (us-east-2, profile aws-toolkit)

## Summary

The `Galaxy-dev-Orchestration` stack and its four additive platform entries
deployed cleanly (task 10.1 fully verified). The first deploy smoke (task 10.2)
proved the **guard rails** (401/403), the **seed → order → decompose →
plan-build** chain, and the **hub-completed durable wait (TM-ORCH-03)**, but the
full multi-item plan completion was **blocked by the hub listener-registration
defect (m-1253)** — three listeners shared one consumer_id, so only the
service-ordering bus rule existed and orchestration self-events never reached
the coordinator.

**The m-1253 fix (three consumers) was implemented (infra half, commit
10cc1e8a) and REDEPLOYED + VERIFIED** (see "Redeploy" below): three bus rules
(one per consumer), three delivery queues + DLQs, three ESMs on the coordinator,
the legacy single-consumer registration retired. The registration defect is
**RESOLVED at the infra level**.

**The 10.2 full-chain smoke remains BLOCKED — by a different, backend-scoped
defect (m-1255).** With the registration fixed, the plan builds and items start,
but the items cannot COMPLETE: the hub `/invoke` path is unreliable — the stub's
deterministic activation ids (`sha256(GALAXY_STUB_SEED:counter)`, counter resets
per warm environment) collide with the hub's 7-day-TTL correlation store
(`duplicate-external-ref`, non-retryable) on every cold start, and a cold
`/invoke` (measured 8.9–14.5 s) exceeds the orchestration hub_client's 5 s read
timeout. Items therefore fall to fallout instead of completing, so the
coordinator's advance (dependents starting) and the full chain cannot be proven
end to end. This is raised for backend-developer (the stub + hub are their
scope; m-1255 was acknowledged in the coordinator half with the stub collision
"out of scope" — it now blocks the deploy smoke). Three genuine infra integration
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

## Task 10.2 smoke — partial (core proven; full chain blocked by m-1255)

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

Blocked / not fully proven (see Blockers — now m-1255, backend scope):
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
2. **Stub `duplicate-external-ref` (m-1255 #2 — major, NOW BLOCKING the smoke).**
   The stub's activation ids are `sha256(GALAXY_STUB_SEED:counter)` where the
   counter is **per warm environment** (resets on every cold start). The hub's
   correlation store is DynamoDB with a **7-day TTL** keyed
   `<systemId>#<externalRef>`. So every cold start regenerates ids the store
   already holds → `duplicate-external-ref` (non-retryable) → the item falls to
   fallout. Measured: a burst of invokes collided while the counter was ≤ the
   store's registered max (M=4) and were ACCEPTED once the counter passed it —
   proving the collision is counter-driven, and that a cold stub (counter reset)
   re-collides. This blocks item completion, hence the coordinator advance and
   the full chain. Raised: board m-1255 (backend-developer acknowledged the stub
   collision "out of scope" for the coordinator half — it now blocks the deploy
   smoke). Fix is in the stub (services/integration-hub-stub — backend scope):
   make the activation id unique per invocation (or exclude regenerated ids from
   the duplicate check).
3. **Cold-start hub `/invoke` timeout (m-1255 #1 — major, contributing).** The
   orchestration hub_client read timeout (5 s) is shorter than a cold `/invoke`
   chain (measured 8.9–14.5 s cold vs ~0.7 s warm), so a cold first invoke raises
   RetryableInvokeError; the retry layer was expected to absorb it, but the
   retries also time out in practice (the cold chain spans several Lambdas).
   Backend-developer noted "read-timeout hardening a follow-up". Contributes to
   the same blocked legs.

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

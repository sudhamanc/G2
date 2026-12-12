# Deploy report — add-orchestration (tasks 10.1 + 10.2)

**Stage:** deploy · **Agent:** devops-engineer · **Date:** 2026-12-12 · **Env:** dev (us-east-2, profile aws-toolkit)

## Summary

The `Galaxy-dev-Orchestration` stack and its four additive platform entries
deployed cleanly (task 10.1 fully verified). The deploy smoke (task 10.2) proved
the **guard rails** (401/403), the **seed → order → decompose → plan-build**
chain, and — critically — the **hub-completed durable wait (TM-ORCH-03)**: a
plan item's `design` step ran end to end (hub `/invoke` → integration-hub stub →
the stub's signed callback completed the durable wait via
`SendDurableExecutionCallbackSuccess`). The full multi-item plan completion,
fallout/retry and jeopardy legs are **blocked by a hub listener-registration
defect** (root-caused below) plus two code-level issues; those are raised on the
board for their owners. Three genuine infra integration gaps were found and fixed
additively during the dry-run (m-1251, m-1252, m-1254).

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
- `Galaxy-dev-Orchestration.DeliveryQueueUrl` = https://sqs.us-east-2.amazonaws.com/203407759531/galaxy-eventhub-orchestration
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

## Task 10.2 smoke — partial (core proven; full chain blocked)

Proven against dev:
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

Blocked / not fully proven (see Blockers):
- Full multi-item plan completion (the coordinator's advance to `secure-site`/
  `confirm` does not fire — the design-completion event is not delivered).
- Scripted failure → fallout → operator retry (a cold-start hub timeout did land
  an item in fallout, but that is not the clean scripted-failure leg).
- Jeopardy raise/clear (the stub calls back synchronously; no delay to trigger it).

## Blockers (root-caused; raised on the board)

1. **Hub listener-registration defect (major — blocks the coordinator advance).**
   The orchestration stack registers THREE hub listeners, all with callback
   `sqs:orchestration` (component=service-ordering, product-ordering,
   orchestration). But the hub derives the bus-rule name from the **consumer_id**
   (`rule_name_for` → `galaxy-eventhub-<consumerId>`, services/event-hub/
   src/event_hub/provisioning.py:166-178) and enforces **one active registration
   per consumer** (DB guard, migration 0008). All three listeners share
   consumer_id `orchestration`, so only the FIRST (service-ordering) gets a bus
   rule; the other two get 409 AlreadyRegistered — which the ensure-idempotent
   registration handler treats as success, so they silently register nothing.
   Evidence: the galaxy-events bus has exactly ONE rule for the orchestration
   queue (`source prefix urn:galaxy:service-ordering`); there is NO rule for
   `urn:galaxy:product-ordering` or `urn:galaxy:orchestration`. Consequence: the
   plan-item completion event (`source=urn:galaxy:orchestration`) is never routed
   to the coordinator queue (queue stays empty), so the advance branch never runs
   and dependent items never start. Raised: board m-1253 (red-flag,
   technical-designer + backend-developer).
2. **Cold-start hub `/invoke` timeout (minor — code).** The orchestration
   hub_client read timeout (5 s) is shorter than a cold `/invoke` chain
   (hub → stub → stub's synchronous callback → hub receiver measured 6.66 s cold,
   0.6 s warm), so a cold first invoke raises RetryableInvokeError. Raised on the
   board for backend-developer.
3. **Stub `duplicate-external-ref` (minor — code).** The stub's deterministic
   seed (`GALAXY_STUB_SEED`) regenerates activation ids that collide with the
   hub correlation store across stub restarts. Raised for backend-developer.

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

No hourly-charged service added. The new stack is scale-to-zero Lambda
(router/coordinator/sweeper/plan-item) + SQS (delivery queue + DLQ) +
EventBridge Scheduler (sweeper) + EventBridge bus rules + DSQL tables + IAM —
all within the free allowance. The three additive redeployments (ServiceCatalog,
ServiceOrdering, ProductOrdering) are env/prop changes only.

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

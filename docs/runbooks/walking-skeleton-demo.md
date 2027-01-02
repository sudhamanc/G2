# Runbook: walking-skeleton demo (dev)

Operates the one-command walking-skeleton demo `scripts/demo-walking-skeleton.py`
(roadmap row 9, `wire-walking-skeleton-demo`): idempotent configuration of the
delivered dev stack through the delivered management APIs (Cosmos/OSO registry
entries and 12 mappings, simulator callback URLs, CPQ template row), Act 1–4
of one Acme three-site order, the single-site compensation probe and the
dead-letter list → inspect → redrive leg. It also covers the locally run Studio
dead-letter walkthrough and the operator-gated **leg 5** and **`perf`** runs of
`scripts/smoke_capability_routing.py` (unchanged).

It also carries the operator gate for **`bind-plan-items-to-their-site`**
(roadmap row 10): every plan item records the site its work is for at
creation (`plan_builder` / `commands`), so the main order's 12 plan items carry
`site-a`, `site-b` and `site-c` and the Cosmos and OSO work requests carry
their `siteRef`. Plans stored before this change keep NULL sites — there is no
back-fill — and the demo creates fresh run-suffixed artifacts each run.

All commands run against **dev** (profile `aws-toolkit`, region `us-east-2`).
The script never prints a secret value; output carries ids, states, reasons and
links only.

## 1. Preconditions

- **Dev stacks deployed** in the order of `docs/runbooks/deploy-dev.md`,
  including **§3r** (Cosmos and OSO fulfillment simulators) and the delivered
  IntegrationHub, EventHub, ProductCatalog, ServiceCatalog, ProductOrdering,
  ServiceOrdering, Orchestration, ProjectManagement and WebHosting stacks.
- **AWS session:** `aws login --profile aws-toolkit` (if credentials expired,
  re-run this; the script exits `2` with a `BLOCKED` message otherwise).
- **Stack outputs refreshed:** `infra/cdk-outputs.dev.json` present and current
  (`node scripts/merge-cdk-outputs.mjs` after a deploy). The script reads these
  outputs (every API URL is guarded to
  `https://*.execute-api.us-east-2.amazonaws.com`):
  `Galaxy-dev-IntegrationHub.ApiUrl`, `Galaxy-dev-EventHub.EventHubApiUrl`,
  `ApiEndpoint` of ProductCatalog, ServiceCatalog, ProductOrdering,
  ServiceOrdering, Orchestration, ProjectManagement, CosmosSimulator,
  OsoSimulator, CpqSimulator, `Galaxy-dev-CpqSimulator.StateTableName`,
  `Galaxy-dev-WebHosting.StudioUrl` / `PortalUrl`,
  `Galaxy-dev-Identity.UserPoolDomain` / `UserPoolId` / `UserPoolClientId`.
- **boto3 for the live run.** `boto3` and `tests/integration/cognito_auth.py`
  are imported lazily, so `--help` and `--dry-run` need only the standard
  library. `--dry-run` still reads the stack outputs file (default
  `infra/cdk-outputs.dev.json`, or `--outputs PATH`); a missing or unreadable
  file exits `2`. Use `uv run --with boto3 python …` where boto3 is not
  installed in the interpreter (the script's own `BLOCKED` message names that
  form).
- **Seeded identities and secrets** (deployed; no extra step):
  `galaxy-admin` (`adminFullAccess`), `galaxy-pm` assigned to `customer-a`,
  `eventOperator` group/role; secrets by name only —
  `galaxy/dev/identity/admin-user-password`,
  `galaxy/dev/identity/pm-user-password`,
  `galaxy/dev/<sys>-simulator/api-key`,
  `galaxy/dev/integration-hub/registry/<sys>/api-key` (mirrored when absent),
  `galaxy/dev/integration-hub/registry/<sys>/callback-hmac` (adopted; described
  only).

## 2. Commands

### 2a. The demo run (one command)

```bash
# from the repository root
AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py
# or, where boto3 is not installed in python3:
AWS_PROFILE=aws-toolkit uv run --with boto3 python scripts/demo-walking-skeleton.py
```

Stages run in fixed order (`STAGES`): preflight → registration → hub listener →
Act 1 → CPQ template alignment → Act 2 → Act 3 → Act 4 → compensation probe →
dead-letter leg; `finally` always runs `restore_all` (reset `cpq`, `cosmos`,
`oso`; re-set `callbackUrl` on `cosmos` and `oso` to
`${IntegrationHub.ApiUrl}/callbacks/<sys>` with a read-back assert; restore the
CPQ template row).

Exit codes: **`0`** every assertion held; **`1`** an assertion or a restore
failed (`RESTORE FAILED` names the failing call and its runbook command);
**`2`** configuration, prerequisite or overall `--timeout` error (`BLOCKED`).

| Flag | Default | Use |
|---|---|---|
| `--dry-run` | off | print the planned request bodies (one JSON document on stdout, summary on stderr) and exit `0` with **zero network calls** — no AWS or Cognito credentials needed, but it still loads the stack outputs file (default `infra/cdk-outputs.dev.json`, or `--outputs PATH`): missing, unreadable or URL-guard-refused → exit `2` |
| `--outputs PATH` | `infra/cdk-outputs.dev.json` | point at another stack outputs JSON |
| `--run-id RUN_ID` | random 8 hex chars | alphanumeric run suffix for the run-suffixed catalog artifacts; set it so a run's artifacts are easy to find and to re-run |
| `--timeout SECONDS` | `480` | overall wall-clock budget; exceeded → `BLOCKED`, exit `2` |
| `--hold-dead-letter` | off | after seeding and inspecting the DLQ message, print the local Studio link and wait for the operator's confirmed redrive instead of redriving via the API |
| `--hold-timeout SECONDS` | `120` | bounded wait for `--hold-dead-letter`; on expiry the run fails with the last observed list (exit `1`) |
| `--allow-url` | off | **local self-check only**: accepts loopback hosts (`localhost`, `127.0.0.1`, `[::1]`) over `https` without userinfo in place of the execute-api host guard; `http`, userinfo and every non-loopback host are still refused. All guarded API URLs in the outputs must be loopback for it to pass |

### 2b. Dry-run preview (offline, no network)

`--dry-run` still loads the stack outputs file before printing anything: it
reads `infra/cdk-outputs.dev.json` by default, or the file passed with
`--outputs`. Without an outputs file it exits `2` with
`BLOCKED  — outputs file not found: <path> (deploy the dev stacks or pass --outputs)`.
With the dev outputs present at the default path, or a copy passed with
`--outputs`, no network call is made:

```bash
# with the dev stack outputs at the default path (infra/cdk-outputs.dev.json)
AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py --dry-run --run-id demo1

# or with an explicit outputs file
AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py \
  --outputs <path/to/outputs.json> --dry-run --run-id demo1
```

**Expected:** exit `0` (outputs file present and guarded); stderr prints
`dry run — run id demo1, timeout 480s, hold-dead-letter off (hold-timeout 120s)`
and `planned bodies: cpqScenario, cpqSubmissions, cpqTemplateAlignment, decompositionRule, fulfillmentPattern, integrationSystems, mappings, patternDryRun, probeProductOrder, productSpecification, productSpecificationDraft, seededEvent, serviceSpecification`;
stdout is one JSON document carrying exactly 2 `integrationSystems`
(`cosmos`, `oso`) each with 4 operations, 12 `mappings` (6 per system), the
4-step `callSystem`-only `fulfillmentPattern`, the `decompositionRule` with
`multiplicity: perSite`, `probeProductOrder` and `seededEvent`. A missing or
unreadable outputs file, and URL-guard refusals (for example an `http://`
outputs value), exit `2` with `BLOCKED  — …`.

### 2c. The operator-confirmed dead-letter variant

```bash
AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py --hold-dead-letter --hold-timeout 120
```

Prints `hold  local Studio dead letter — http://127.0.0.1:5174/operations/dead-letter?messageId=<seeded-id>`
and waits while polling `GET /deadLetter` every 3 s **without** redriving; when
the operator confirms in the local Studio and the message leaves the list it
asserts absence and continues; on timeout it prints the last observed list
(exit `1`). Start the local Studio first (§2d).

### 2d. Local Studio for the dead-letter view (dev server only)

```bash
GALAXY_EVENT_HUB_PROXY_TARGET=https://<Galaxy-dev-EventHub EventHubApiUrl output> \
VITE_EVENT_HUB_API_BASE_URL=/ \
VITE_COGNITO_DOMAIN=https://<cognito-hosted-ui-domain> \
VITE_COGNITO_CLIENT_ID=<Galaxy-dev-Identity.UserPoolClientId> \
VITE_COGNITO_REDIRECT_URI=http://localhost:5174/ \
VITE_PRODUCT_CATALOG_API_BASE_URL=https://<product-catalog-api-host> \
VITE_SERVICE_CATALOG_API_BASE_URL=https://<service-catalog-api-host> \
VITE_ORCHESTRATION_API_BASE_URL=https://<orchestration-api-host> \
npm run dev -w apps/studio
```

- `VITE_EVENT_HUB_API_BASE_URL=/` means **same-origin**; the client appends
  `/tmf-api/event/v4`. **Empty or unset means not configured**: the view shows
  the notice `The dead-letter view is not configured — set VITE_EVENT_HUB_API_BASE_URL for this app.`
  (`data-testid="dead-letter-not-configured"`) with no list, no empty state and
  no request.
- `GALAXY_EVENT_HUB_PROXY_TARGET` is a **non-`VITE_`** variable read by
  `apps/studio/vite.config.ts` only (never exposed to the bundle). It must be
  `https://<api>.execute-api.us-east-2.amazonaws.com` with no credentials,
  path, query or hash — anything else stops the dev server at config load.
  Unset/blank means no proxy (calls `/tmf-api/event/*` 404 locally and the view
  shows its retryable error state). The proxy forwards `/tmf-api/event` with
  the request's `Authorization`, `X-Correlation-Id` and `Idempotency-Key`
  unchanged, `changeOrigin: true`, `secure: true`, no rewrite and no header
  logging; `build` carries no proxy.
- Expected: Vite prints `Local: http://localhost:5174/` (`127.0.0.1`, port
  5174, `strictPort`). Sign in as `galaxy-admin` or an `eventOperator` user;
  open `http://localhost:5174/operations/dead-letter` (nav **Dead letter**).

### 2e. Leg 5 and `perf` of the capability-routing smoke (operator-gated)

Runs **unchanged** after the registration above:

```bash
AWS_PROFILE=aws-toolkit python3 scripts/smoke_capability_routing.py --legs 5,perf
```

It reads `infra/cdk-outputs.dev.json` lazily after argument parsing, resolves
a registered system's operation (`activateWork` with `completion: callback`
qualifies) and counts simulator `workRecords`. It creates run-suffixed
resources by design (there are no delete routes for capability artifacts) and
removes its throwaway Cognito users unless `--keep-users` is passed; the
optional `--results PATH` writes a JSON summary of checks and perf stats (no
secrets). Record the result and the measured p50/p95/p99 in the change's
`factory/` records and summarise them in §10 below. Never mark them passed
without a run.

### 2f. Operator gate for `bind-plan-items-to-their-site` (row 10)

No new AWS resource, DDL, migration, index, secret or IAM permission is added;
the single pre-approved dev release redeploys the orchestration service and
releases the simulator settings fix (`6c858055`) and the demo registration fix
already on main. Nothing is provisioned by the change, so the keep/cleanup
decision on existing dev resources stays with the human.

```bash
# The one pre-approved dev release, run once by devops-engineer after assign
# accepts the test and review evidence (AGENTS.md §4.4); no other cdk deploy form:
node scripts/release.mjs apply --target=dev
# Shared release smoke, after the release:
node scripts/smoke-test.mjs
# The demo, once the outputs are refreshed (node scripts/merge-cdk-outputs.mjs):
AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py
# Leg 5 + perf, unchanged, operator-gated:
AWS_PROFILE=aws-toolkit python3 scripts/smoke_capability_routing.py --legs 5,perf
```

**Expected (recorded as pending until an operator runs them):** the release
exits `0` (exit `1` or `3` is routed as an issue, never worked around); the
shared smoke passes; the demo exits `0` — the Act 3 plan check asserts the plan
state, 12 items carrying `site-a`/`site-b`/`site-c` (four per site), pattern id
and version 1, and job states in the item-state vocabulary, the Cosmos and OSO
work requests carry their `siteRef` and are accepted, the scripted site failure
is recovered from the fallout queue, and the order completes `completed`.
Leg 5 + `perf` is unchanged; record its pass/fail and p50/p95/p99 per §3.

**Plans stored before this change keep NULL sites (no back-fill).** The demo
reads no stored plan: it builds fresh run-suffixed catalog, pattern and rule
artifacts and a new three-site order each run. The script's plan check asserts
only the attributes the plan read carries — state, the 12 items and their
sites, pattern id and version 1, and job states — and no optional plan field
the service does not return.

## 3. Budgets and where each is asserted

| Budget | Target | Where asserted |
|---|---|---|
| One demo run wall clock | target ≤ 5 min typical, hard cap 8 min (`--timeout` default 480 s; per-stage waits bounded) | script internal timer (`ensure_budget` before every poll; exceeded → exit `2`); integration test asserts the timeout config (task 4.3, test stage); operator record (§10) |
| Jeopardy leg timing | raised on all six activate jobs ≤ 60 s, each after its `PT18S` wait (`jeopardyAfter`), read from the audit trail; cleared ≤ 60 s after completion (`pollInterval` `PT5S`, poll confirms ≈ 23 s) | script polling deadlines (`JEOPARDY_RAISE_TIMEOUT_S`, `ORDER_COMPLETION_TIMEOUT_S`); fails with the last observed projection on timeout |
| Fallout leg timing | fallout task readable ≤ 60 s after the failing step starts; retry completes the item ≤ 90 s after the action; probe plan `partial` ≤ 30 s after the compensate action | script polling deadlines (`FALLOUT_READY_TIMEOUT_S`, `RETRY_COMPLETE_TIMEOUT_S`, `PROBE_PARTIAL_TIMEOUT_S`) |
| Demo request budget | first run ≤ 30 management calls for registration/listener/simulator config; whole first run ≤ 160 HTTP requests; re-run ≤ 90 requests (idempotent skips) | integration test counts requests against the fake (`tests/integration/test_walking_skeleton_demo.py`, test stage) |
| Dead-letter view requests | exactly 1 list request per load/retry/refresh; 0 redrive requests when the confirmation is dismissed; 0 requests when unconfigured or role refused; poll interval ≥ 30 000 ms (`FALLBACK_POLL_MS`) | Studio component tests (fake call log, fake timers) |
| Redrive command | 1 request per confirmation, `Idempotency-Key` header and **no body**; a duplicate confirmation re-sends the same key and causes no second effect | component tests + event-hub WSGI harness test (test stage) |
| Registration resources | 2 registry entries (`cosmos`, `oso`), 12 mappings (6 per system: activate request/response/status, getwork response, cancel request, listwork request), 1 hub listener, 1 DLQ seed message (removed by redrive) | script assertions + integration test |
| Run artifacts and cleanup | run-suffixed catalog artifacts (active spec, draft spec, CFS, pattern, rule) plus the main order, probe order/plan and the seeded message; cleanup is operator-run (§6); source-queue copy expires at 4-day retention | script summary + this runbook |
| Idle cost | 0 — no new AWS resource, no always-on charge; the demo listener's queue, DLQ and rule are provisioned by the delivered `POST /hub` registration | design constraint; no infra diff in the change |
| Inherited smoke `perf` budgets | resolution p95 ≤ 250 ms / p99 ≤ 500 ms; capability/adapter/route CRUD p95 ≤ 500 ms / p99 ≤ 1000 ms; manual-task read p95 ≤ 300 ms; completion p95 ≤ 700 ms / p99 ≤ 1500 ms; plan build p95 overhead ≤ 500 ms for 10 contexts; 1 resolution per distinct (capability, context), 0 on duplicate trigger | operator run of `scripts/smoke_capability_routing.py --legs 5,perf`; recorded in `factory/` records and §10 |
| Inherited leg 5 assertions | route by context resolves to adapter A; unmatched capability creates exactly 1 manual task with 0 outbound calls (simulator `workRecords` delta 0); retry / new rule / vendor swap behaviour | same operator run |

## 4. Operator IAM actions exercised

No IAM user, role or policy is created. The operator profile `aws-toolkit`
exercises the minimum:

| Service | Actions | Scope |
|---|---|---|
| Secrets Manager | `DescribeSecret`, `GetSecretValue`, `CreateSecret` | `GetSecretValue` reads `galaxy/dev/identity/admin-user-password`, `galaxy/dev/identity/pm-user-password`, `galaxy/dev/<sys>-simulator/api-key`; `CreateSecret` is called **only** for `galaxy/dev/integration-hub/registry/<sys>/api-key` when absent (same value, never printed) |
| Secrets Manager (describe only) | `DescribeSecret` | `galaxy/dev/integration-hub/registry/<sys>/callback-hmac` is adopted by ARN and **described only — never read with `get_secret_value`** (ADV-3 m-5309) |
| DynamoDB | `GetItem`, `UpdateItem` | the CPQ simulator state table (`Galaxy-dev-CpqSimulator.StateTableName`, table `cpq-simulator-state`), row `pk TEMPLATE#tpl-ott-dia-3site` / `sk TEMPLATE`, two paths only — the one data write, restored in `finally` |
| SQS | `GetQueueUrl`, `SendMessage` | `galaxy-eventhub-walking-skeleton-demo-dlq` (one seeded message) |
| Cognito | `InitiateAuth` (`USER_PASSWORD_AUTH`) | `galaxy-admin` and `galaxy-pm` in `Galaxy-dev-Identity` |

Secrets are read at run time, in memory only, and never printed, logged or
written to the repo (`_safe_body` shows only TMF `code`/`reason`/`message` or
sorted key names; no header is logged).

## 5. Recording the operator-gated runs

The live demo run, the local Studio dead-letter walkthrough and leg 5 + `perf`
are operator-gated (never run in the build or CI). After a run record in the
change's `factory/` records — and summarise here — only ids, states, links and
measured stats (never a token, password or secret):

- the run id and exit code; the printed `run artifacts:` and `links:` lines
  (`spec`, `draftSpec`, `cfs`, `pattern`, `rule`, `listener`, `mainOrder`,
  `plan`, `falloutTask`, `probeOrder`, `probePlan`, `probeFalloutTask`,
  `seededMessageId`, `project`, and the Studio/Portal/local-Studio links);
- the local Studio dead-letter step (message id, redrive outcome, whether it
  ran with `--hold-dead-letter`);
- leg 5 pass/fail and `perf` p50/p95/p99 per budget row of §3.

## 6. Run-suffixed artifacts and cleanup

Everything the run creates is identifiable by its run suffix (`--run-id` or
the random 8 hex chars). The `finally` block already restores the environment
(simulator resets, callback URLs, CPQ template row); the rest is durable demo
data:

| Artifact | Left behind | How to clean up |
|---|---|---|
| Active product specification `Walking Skeleton OTT Security <run>`, draft `… Draft <run>`, CFS `Walking Skeleton CFS <run>`, fulfillment pattern `walking-skeleton <run>`, decomposition rule | yes — **no DELETE routes** for patterns/rules (and none for the catalog artifacts created this way) | leave as identifiable run-suffixed demo data, or full dev teardown (`docs/runbooks/deploy-dev.md` §5) |
| Main order (12 plan items carrying `site-a`, `site-b`, `site-c`, `completed`), its plan, its resolved fallout task — the Cosmos and OSO work requests carry their `siteRef` | yes | data only; no delete route |
| Probe order (`inProgress`) and probe plan (`partial`, 3 completed / 1 cancelled) | yes — a deliberate open probe order; each re-run leaves another run-suffixed probe | data only; teardown per `docs/runbooks/deploy-dev.md` §5 |
| Hub listener `sqs:walking-skeleton-demo` (`query component=orchestration`), queue `galaxy-eventhub-walking-skeleton-demo` (4-day retention) and DLQ `galaxy-eventhub-walking-skeleton-demo-dlq` (14-day retention) | yes | `DELETE <EventHubApiUrl>/tmf-api/event/v4/hub/<listener-id>` with an admin token — delivery stops immediately (the rule is removed and the row retired); the hub-owned queues are reclaimed by the hub's sweeper after a grace period and reused by a re-registration |
| Redriven copy of the seeded message in the listener's source queue | yes | expires by the queue's 4-day retention (the listener has no consumer) |
| CPQ template row | restored in `finally` | see §7 if the run was killed |
| Simulator run state (`WORK#`, `RECORD#`, `IDEM#`, `SUBMISSION#`) | cleared by the `finally` reset | `POST /_sim/<sys>/reset` after a killed run |

The hub unregister and the simulator reset/re-set need an admin token; set the
bases from `infra/cdk-outputs.dev.json` and sign in as `galaxy-admin` (the
token commands are the same pattern as
`docs/runbooks/intake-routing-and-agreement.md` §0):

```bash
HUB_URL=<Galaxy-dev-IntegrationHub ApiUrl output>
EVENT_URL=<Galaxy-dev-EventHub EventHubApiUrl output>
COSMOS_URL=<Galaxy-dev-CosmosSimulator ApiEndpoint output>
OSO_URL=<Galaxy-dev-OsoSimulator ApiEndpoint output>
CPQ_URL=<Galaxy-dev-CpqSimulator ApiEndpoint output>
EVENT_BASE="$EVENT_URL/tmf-api/event/v4"

# Unregister the demo listener (use the id printed in `listener=<id>`):
curl -s -X DELETE "$EVENT_BASE/hub/<listener-id>" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

## 7. Recovery commands

`finally` restores simulators, callback URLs and the CPQ template on every
exit except a hard kill (`SIGKILL`). Use these commands after a killed run or
a persisted failure (an admin token and the bases from §6).

| Situation | Recovery |
|---|---|
| A killed run left the CPQ template pointed at the draft spec (orders referencing the draft are refused until restored) | re-run the script (it re-points and restores the template), or restore the row with the DynamoDB command below using the origin values (`GET <CpqSimulator ApiEndpoint>/_sim/cpq/templates/tpl-ott-dia-3site` with an admin token) |
| A killed run left a simulator on a non-`happy-path` scenario or cosmos `callbackUrl: null` (callbacks stay suppressed until re-pointed) | `POST /_sim/<sys>/reset` (restores seeded defaults: scenario `happy-path`, seed `demo-seed-1`, latency 0, failureRate 0, callbackDelayMs 500, timeoutHoldMs 20000; **preserves `callbackUrl`**), then `PUT /_sim/<sys>/config {"callbackUrl": "<IntegrationHub.ApiUrl>/callbacks/<sys>"}` and read back `GET /_sim/<sys>/config` |
| Registration drift or a missing listener | re-run the script — idempotent (409 `AlreadyRegistered` reuses the active listener, matching mappings skip, drift creates a new mapping version and activates it) |
| Seeded DLQ message still listed (run killed before the redrive) | `POST "$EVENT_BASE/deadLetter/<messageId>/redrive"` with a fresh `Idempotency-Key` and no body; a message no longer in any active DLQ answers 404 `NotFound` |
| Expired AWS session | `aws login --profile aws-toolkit` |
| Jeopardy / fallout / retry wait timed out | the script printed the last observed projection; check the simulator config (`GET /_sim/<sys>/config`: scenario, `callbackDelayMs`, `callbackUrl`) and the listener state, then re-run |
| `RESTORE FAILED` printed | apply the named runbook command (below or the simulator reset/callback URL re-set), then re-run |

CPQ template restore (operator DynamoDB update, the one data write — set
`:vid` to the recorded origin `productSpecification.id` and `:cid` to the
recorded origin `relatedParty[0].partyOrPartyRole.id`; the seeded values are
the ones the script read first):

```bash
aws dynamodb update-item \
  --table-name cpq-simulator-state \
  --key '{"pk": {"S": "TEMPLATE#tpl-ott-dia-3site"}, "sk": {"S": "TEMPLATE"}}' \
  --update-expression 'SET productOrder.productOrderItem[0].product.productSpecification.id = :vid, productOrder.relatedParty[0].partyOrPartyRole.id = :cid' \
  --expression-attribute-values '{"\":vid\": {\"S\": \"<origin spec id>\"}, \":cid\": {\"S\": \"<origin customer id>\"}}' \
  --profile aws-toolkit --region us-east-2
```

Simulator reset and callback URL re-set:

```bash
# reset clears run state and restores seeded defaults (callbackUrl is preserved)
curl -s -X POST "$COSMOS_URL/_sim/cosmos/reset" -H "Authorization: Bearer $ADMIN_TOKEN"
curl -s -X POST "$OSO_URL/_sim/oso/reset" -H "Authorization: Bearer $ADMIN_TOKEN"
curl -s -X POST "$CPQ_URL/_sim/cpq/reset" -H "Authorization: Bearer $ADMIN_TOKEN"

# re-point the callback URLs at the hub receiver and read them back
curl -s -X PUT "$COSMOS_URL/_sim/cosmos/config" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d "{\"callbackUrl\": \"$HUB_URL/callbacks/cosmos\"}"
curl -s -X PUT "$OSO_URL/_sim/oso/config" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d "{\"callbackUrl\": \"$HUB_URL/callbacks/oso\"}"
curl -s "$COSMOS_URL/_sim/cosmos/config" -H "Authorization: Bearer $ADMIN_TOKEN"
curl -s "$OSO_URL/_sim/oso/config" -H "Authorization: Bearer $ADMIN_TOKEN"
```

## 8. The hosted Studio shows the not-configured notice

The hosted Studio's runtime config sets no event-hub address and CloudFront
does not forward `/tmf-api/event/*`. Until
`assign-projects-through-user-groups` (consolidate row 33) adds that forwarding
and sets its event-hub address to the **same origin** (`'/'`), opening the
dead-letter route on the hosted Studio shows the **not-configured notice**
(`The dead-letter view is not configured — set VITE_EVENT_HUB_API_BASE_URL for this app.`,
`data-testid="dead-letter-not-configured"`) with **no list, no redrive and no
request** — never an empty queue. For that reason the dead-letter walkthrough
uses the locally run Studio through the Vite dev proxy (§2d); no hosted proof
is claimed. Studio live channels (`/orders/{orderId}`, `/ops/fallout`), the
bridge, the authorizer extension and the CSP `connect-src` are not provisioned
in this change — the demo runs the delivered **no-live leg**: the stale banner
(`data-reason="not-configured"`) renders from the first load and projections
are re-read at most every 30 seconds.

## 9. Carry-forwards and ownership

- **Full-platform row 19 `add-studio-ops-cockpit`** — Studio live channels
  (`/orders/{orderId}`, `/ops/fallout`), their fan-out bridge, the Cedar-gated
  authorizer extension, the CSP `connect-src`, and the ADV-2 bridge channel
  validation / authorizer `cognito:groups` role mapping.
- **Row 33 `assign-projects-through-user-groups`** — hosted Studio
  `/tmf-api/event/*` forwarding and hosted event-hub address, the Portal live
  connection, and the read-only `orderId` filter on `listMilestone`.
- **Row 24 `refresh-architecture-brief`** — the architecture-brief refresh
  (release notes are supplied in this change's handoff for that owner).
  `docs/architecture/**` and `docs/adr/**` are not edited by this change.
- **`CHANGELOG.md`** — held by another running change; not edited here.
- **Delivered advisories SEC-1 and SEC-2** on the delivered Studio screens are
  not addressed by this change.

## 10. Recorded results (operator gate)

Status at the docs stage: the offline checks below were run; the live gates
are **pending** until an operator runs them (recorded at the deploy stage and
summarised in §5; never marked passed without a run).

| Check | Command | Result |
|---|---|---|
| Offline `--help` (no boto3 import) | `python3 scripts/demo-walking-skeleton.py --help` | pass (exit `0`) |
| Offline dry-run, zero network | `AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py --outputs <path/to/outputs.json> --dry-run --run-id demo1` | pass (exit `0`, 2 entries, 12 mappings, 4-step `callSystem` pattern; requires the outputs file — the default `infra/cdk-outputs.dev.json` or a copy passed with `--outputs`) |
| Offline dry-run with no outputs file | `python3 scripts/demo-walking-skeleton.py --dry-run --run-id demo1` (no `infra/cdk-outputs.dev.json`) | exit `2`, `BLOCKED  — outputs file not found: … (deploy the dev stacks or pass --outputs)` — the dry-run reads the outputs file first |
| Offline URL-guard refusals | dry-run with an `http://` outputs value / non-execute-api host / missing outputs | pass (exit `2`, `BLOCKED`) |
| Row 10 dev release (operator gate) | `node scripts/release.mjs apply --target=dev` | **pending** — deploy stage, recorded in the change's `factory/deploy-report.md` |
| Row 10 shared smoke (operator gate) | `node scripts/smoke-test.mjs` | **pending** — deploy stage |
| Live demo run | `AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py` | **pending** — the corrected plan check asserts state, 12 items with `site-a`/`site-b`/`site-c`, pattern version and states; the Cosmos and OSO work requests carry their `siteRef`; the scripted failure is recovered and the order completes |
| Live demo run, operator-confirmed redrive | `AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py --hold-dead-letter --hold-timeout 120` (local Studio per §2d) | **pending** |
| Leg 5 + `perf` | `AWS_PROFILE=aws-toolkit python3 scripts/smoke_capability_routing.py --legs 5,perf` | **pending** — record leg 5 pass/fail and p50/p95/p99 per §3 |

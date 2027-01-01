# Threat model — bind-plan-items-to-their-site (orchestration)

- **Stage:** threat-model (after detailed design) · **Author:** security-reviewer · **Date:** 2027-01-01
- **Change:** `bind-plan-items-to-their-site` · **Run:** `3d94bc16-d943-4ad2-908a-3943d62b61de`
- **Inputs:** `openspec/changes/bind-plan-items-to-their-site/proposal.md`, `design.md` (HLD Security + Detailed design §1–§14),
  `specs/orchestration/spec.md`, `docs/adr/0053-plan-item-site-binding-at-creation.md`, `docs/architecture/architecture-brief.md`,
  `contracts/openapi/orchestration.yaml`, `contracts/asyncapi/orchestration.yaml`, `services/orchestration/src/orchestration/`
  (`plan_builder.py`, `commands.py`, `reads.py`, `events.py`, `item_execution.py`, `manual_tasks.py`, `repository.py`, `router.py`),
  `services/integration-hub/src/integration_hub/` (`invoke.py`, `ssrf.py`, `receiver.py`, `domain.py`),
  `packages/fulfillment-dsl/src/galaxy_fulfillment_dsl/expand.py`, `packages/py-common/src/galaxy_common/{policy,secrets}.py`,
  `infra/lib/identity-stack.ts`, `infra/lib/orchestration-stack.ts`, `scripts/demo-walking-skeleton.py`,
  `openspec/changes/archive/2026-12-12-add-orchestration/factory/threat-model.md` (TM-ORCH baseline),
  AGENTS.md §2, §7, §8.6, board decisions m-5504, m-5505, m-5529, m-5530, m-5531, m-5532.
- **Verdict:** **PASS** — no blocker or major risk is missing a mitigation. The change adds no entry point, no trust
  boundary, no credential, no IAM permission, no schema and no new outbound host; every new data flow is gated by a
  delivered control (expander regex, bound-parameter SQL, Cedar fail-closed gates, hub SSRF guard + URL encoding,
  event-envelope `assert_no_secrets`, JSONata data-only mapping). Residual risks are accepted and recorded in §7.
  Three advisory observations (ADV-1…3, non-actionable) are recorded in §9.

---

## 1. Scope of this threat model

What the change does (design.md §1, D1–D8, ADR-0053): every plan item records the site its work is for. One pure
helper in `services/orchestration/src/orchestration/plan_builder.py` (`bound_site`, `bind_item_site`) applies the rule
after expansion at both insert paths — plan build (`plan_builder.py:588`; insert at `:763` unchanged) and amendment
additions (`commands.py:1072`; insert at `:1219` unchanged): fan-out branch site first, else the sole site of the
service order item (`sites_of`, de-duplicated), else none. The stored `orchestration_plan_item.site_id` is written
once at creation and never rewritten. Reads, the `siteId` filter, the four site-declaring plan-item events, the
manual task and the call-step payload already read the stored column and change no code; the demo script drops the
`processFlowSpecification` assertion; the two contracts receive description-only edits.

**Verified at this stage against the working tree (base `8e2f56b6`):**

- `git diff --stat 8e2f56b6 -- contracts services infra packages scripts tests` → only
  `contracts/asyncapi/orchestration.yaml` (+17/−2) and `contracts/openapi/orchestration.yaml` (+10/−1); the printed
  diff is description-only (no type, `required`, enum, operation, channel, security scheme or version change).
- No code change is in the tree yet; design-stage facts below are read from the base code and cited.
- Repository evidence: `rg -n -U "UPDATE orchestration_plan_item[^;]*site_id"` and the manual-task equivalent return
  no match in `repository.py` (no UPDATE names `site_id`); `site_id` occurrences are column lists, the `INSERT`
  parameter (`repository.py:1488`, `:1789`) and the `list_items` `WHERE` condition (`repository.py:562`).

**Touched surfaces:** the orchestration API reads and commands that read or write the stored site; the
orchestration → service-ordering / service-catalog upstream reads; the orchestration → integration-hub → Cosmos/OSO
outbound call; the orchestration outbox/EventBridge/SQS item events; the durable item execution and its internal
control callbacks; the operator-run demo script.

**Untouched surfaces (recorded, not re-modelled here):** CPQ M2M inbound to product-ordering, simulator webhooks and
the hub callback receiver (no new endpoint, field or signing path), the JSONata mappings (no change), all UIs
(`apps/studio`, `apps/project-portal` unchanged), agents/MCP tools (no change, §7 below), model profiles and model API
keys (no agent change, out of scope), and all `infra/**` (no CDK diff, IAM, secret, queue, schedule or table).

---

## 2. Assets and data classification

| Asset | Classification | Where it lives | Handling in this change |
|---|---|---|---|
| Plan item's recorded site `orchestration_plan_item.site_id` (customer site identifier / `service.place` id, e.g. `site-a`) | **Confidential customer-project / order data**; an identifier — **not PII** (no address, contact, name) and **not a secret/credential** | Aurora DSQL existing typed `text` column (`migrations/0002`, nullable) | Written once by the two insert paths (bound parameter); read by authorized job/plan reads, the `siteId` filter, the four event builders, manual-task copy and `load-context` |
| Plan, plan items, dependencies, states, PONR, revision rows | Business-confidential, customer-scoped | DSQL; TMF701 reads | Unchanged writes (the site rides in the same transaction) |
| Manual task `site_id` (`orchestration_manual_task.site_id`, `migrations/0026`) | Business-confidential | DSQL | Copied once from the item at task creation (`item_execution.py:1015`); read at `manual_tasks.py:207-208` |
| Outbound work request (`serviceOrderItemId`, `siteId` → mapped `siteRef`, `serviceCharacteristic`) | Confidential customer-project data | Built in `load-context` (`item_execution.py:421-425`); sent to the registered system via hub `POST /invoke` | One identifier added by the binding; payload shape unchanged; hub logging/redaction rules unchanged |
| Plan-item events (`planItem.siteId` on the four that declare it), revision/fallout audit rows | Confidential customer-project data, integrity-critical | Outbox → hub → bus → SQS consumers | Built from the stored column; `assert_no_secrets` on the full envelope unchanged (TM-ORCH-11) |
| Fallout task `failureReason`, `payload` (redacted) | Business-confidential | DSQL `orchestration_fallout_task`; `GET /falloutTask` | Redacted vendor message (`_redact`, ≤ 500 chars); no site on `PlanItemFalloutEvent` |
| Durable execution checkpoints / step results (`load-context` carries `site_id`) | Business-confidential | Lambda Durable Functions history | Order data, not secret/PII; the same class as the delivered `serviceOrderItemId`, `serviceCharacteristic` payload |
| Cognito JWT / M2M client secret (`galaxy/dev/orchestration/m2m-client-secret`), hub registry api-key (`galaxy/dev/integration-hub/registry/<sys>/api-key`), callback HMAC secrets (`galaxy/dev/<component>/callback-hmac`), model API keys (not in scope) | **Secret** | Secrets Manager only (ARN/name references); in memory at runtime | **Untouched**: no secret created, rotated, read or logged by the new code; the site is never a credential |
| Demo operator credentials (`ADMIN_PASSWORD_SECRET`, `PM_PASSWORD_SECRET`) | Secret | Secrets Manager; read in memory by the operator-run script, never printed | Untouched; the new checks add no credential and no API call |

---

## 3. Trust boundaries and entry points

| # | Boundary | Entry points | Authentication / authorization (delivered, unchanged) | Change impact |
|---|---|---|---|---|
| **TB-1** | Caller → orchestration API | HTTPS `/tmf-api/processFlowManagement/v4/*`: reads `GET /job`, `/job/{id}`, `/processFlow`, `/processFlow/{id}`, `/processFlow/{id}/job`, `/manualTask`, `/manualTask/{id}`, `/falloutTask*`, `/orderStatus/{orderId}`, `/auditRecord`; commands `POST /planBuildingTrigger`, `/processFlow/{id}/amendment`, `/cancellation`, `/hold`, `/unhold`, `/falloutTask/{id}/actions`, `/manualTask/{id}/completion` | Cognito access JWT (RS256/JWKS, handler-side, every route) + Cedar per route through `galaxy_common.policy.authorize` (fail closed: deny → 403, VP outage → 503, audit entry; no retry): **`viewOrchestrationData`** for every read (`reads.py:262,768,795,817,856,915,941,967,987,1043`; `manual_tasks.py:241,270`) — permit only `orderOperations` or `integrationEngineer` (`infra/lib/identity-stack.ts:375-378`), `customerProjectManager` deliberately absent (`:371`); **`orchestrationCommand`** for commands (`commands.py:169-179`, `manual_tasks.py:296`) | **Reads now return a value where they returned none**; the `siteId` job filter matches rows it previously did not. No new route, operation, parameter, Cedar action or role |
| **TB-2** | Orchestration → upstream reads | HTTPS REST `GET` service order (service-ordering, TMF641 `service.place`), published pattern resolution (service-catalog, TMF633) | Component M2M identity / forwarded caller token (delivered); no endpoint configuration in orchestration | **The site source** (`service.place[]` `id` or `code`, `plan_builder.py:192-217`) is untrusted external data now bound onto items |
| **TB-3** | Orchestration → integration-hub → registered external systems (Cosmos/OSO simulators) | Hub `POST /invoke` (and the delivery/poll path); hub outbound to the registry host (`rest` transport + JSONata mappings) | Hub M2M bearer + `hub_caller` gate (`invoke.py` docstring, `integration_hub/router.py:17`); target auth `X-Api-Key` from the Secrets Manager registry secret; **SSRF guard validates the fully-substituted URL with the host pinned to the registry entry** (`invoke.py:263-277`; `ssrf.py:99-166,194`); path/query substitution uses `quote(value, safe="")` (`invoke.py:485,534`) | Payload value `siteId` now non-null for ordinary items; it is mapped to `siteRef` by the unchanged JSONata mapping. No new host, secret, mapping or connector |
| **TB-4** | Event bus → consumers (orchestration self, project-management, Studio projection) | `orchestration_outbox` → hub publish → EventBridge custom bus → per-component SQS queues + DLQs | Producer-trust invariant (publish only via hub publisher bound to `sourceComponent=orchestration`; queues IAM-only, m-0919/m-1119); consumers dedupe on `eventId`; events are triggers, not data sources (ADR-0015) | The four site-declaring item events now carry `siteId` when stored non-null; no new event, channel, message or subscription |
| **TB-5** | External systems → hub callback receiver → orchestration durable waits | `POST /callbacks/{systemId}` (hub-owned); internal Lambda durable completion (`SendDurableExecutionCallback*`) | Hub: HMAC-SHA256 over `<timestamp>.<raw body>` with `hmac.compare_digest` and a **5-minute replay window** (`receiver.py:49,95-135`; `REPLAY_WINDOW_S = 300`), or OAuth bearer verified against the registered host through the SSRF guard; unknown/disabled system → 404, no state change. Internal control callbacks: IAM-only, no public endpoint, closed payload models, re-validated against phase + PONR (TM-ORCH-02) | **Unchanged**: no new callback endpoint, payload field or signing path |
| **TB-6** | Orchestration → AWS data planes (DSQL, DynamoDB, Secrets Manager, Verified Permissions, Lambda) | DSQL IAM-auth connections; idempotency/dedupe/correlation tables; `IsAuthorized`; Lambda invoke/callback | Per-function least-privilege grants (`infra/lib/orchestration-stack.ts`); router/coordinator: `dsql:*`, `verifiedpermissions:IsAuthorized`, DynamoDB 5 verbs, `SendDurableExecutionCallback*` on `function:<plan-item>:*`, `secretsmanager:GetSecretValue`, `ssm:GetParameter`; plan-item: own `live`-alias invoke, m2m secret; no `events:PutEvents` (`:483,:670`); `cdk-nag` clean | **No IAM/CDK/DDL change**: no new statement, table, index, secret or parameter (`git diff` empty for `infra/` and `services/**/migrations`) |
| **TB-7** | Operator → demo script → dev APIs | `scripts/demo-walking-skeleton.py` against `https://*.execute-api.us-east-2.amazonaws.com` | Cognito JWT (`galaxy-admin`, `galaxy-pm`); secrets read at runtime in memory, never printed (script docstring `:19,29-30,112`) | Assertions read `siteId` from the existing plan read (`GET /processFlow/{id}`); no added API call, no new credential, same request budget |
| **TB-U** | Untouched: CPQ M2M → product-ordering, simulator webhooks, JSONata mappings, UIs, agents/MCP | — | Delivered (unchanged) | No change; agents read the same `GET /job` / `GET /processFlow/{id}` tool output, which now carries `siteId` (see TM-BIND-29) |

---

## 4. STRIDE analysis

Threat ids `TM-BIND-nn` ("Bind"). Likelihood/impact: L/M/H/C (critical). "Covered" cites the design or delivered code; no
gap remains (§6).

### Spoofing

| ID | Threat | Element | L/I | Required mitigation | Covered? |
|---|---|---|---|---|---|
| TM-BIND-01 | Forged caller identity submits a plan build or amendment and binds a chosen site, or reads sites | TB-1 | L/H | Cognito JWT RS256/JWKS verified handler-side on every route (`router.py` docstring, `tmf_handler`); Cedar decision per request | **Yes** — delivered; no route added or changed |
| TM-BIND-02 | Forged internal control callback drives retry/skip/compensate on a no-site item | TB-5 internal | L/H | `SendDurableExecutionCallback*` granted only to router/coordinator on the plan-item version-qualified resource; no public endpoint; closed payload models; phase/PONR re-validation | **Yes** — delivered TM-ORCH-04/TM-ORCH-02, untouched |
| TM-BIND-03 | Forged/replayed system callback completes a wait | TB-5 | M/H | Hub HMAC-SHA256 over `<timestamp>.<raw body>`, `compare_digest`, 5-minute replay window, exactly-once correlation store; OAuth leg pinned to the registered host through the SSRF guard; no JWT fallback | **Yes** — delivered `receiver.py:49,95-135`; the change adds no callback field |
| TM-BIND-04 | Forged upstream service-order response (impersonating service-ordering) supplies the site | TB-2 | L/H | HTTPS internal transport + component identity (delivered); value then validated by the expander (TM-BIND-12) | **Yes** — delivered TB-2 identity; value validated |
| TM-BIND-05 | Forged event on the bus claims `siteId` for an item | TB-4 | L/M | Producer-trust invariant (hub publisher pinned to `sourceComponent=orchestration`); queues IAM-only; consumers dedupe on `eventId` and re-read state from DSQL/service-ordering (ADR-0015) | **Yes** — delivered; no new event or channel |
| TM-BIND-06 | A caller who may trigger a build/amendment for one order binds sites of another order | TB-1 | L/M | `orchestrationCommand` is a role-level Cedar action on `ProcessFlow` (delivered): `orderOperations`/admin; the same role already holds `viewOrchestrationData` and can read every order's plans. This change adds no authority and no new data the role could not already reach | **Yes** — delivered role model; no widening (see R-7) |

### Tampering

| ID | Threat | Element | L/I | Required mitigation | Covered? |
|---|---|---|---|---|---|
| TM-BIND-07 | **Mass assignment**: caller supplies `siteId` (or other keys) in a command body or query to set/override the recorded site | TB-1 commands | L/H | Command payloads are closed Pydantic models (`extra="forbid"`, `commands.py:110,118,126,134`) — an unknown key is a TMF 400 naming the key and stores nothing (existing test `tests/security/test_orchestration_security.py:1029`); the site is **derived server-side only** from the service order item (`service.place`); `serviceOrderId`/`revisionRef` are bounded `str` fields; no request field assigns a site | **Yes** — design D1 (§1), delivered validators |
| TM-BIND-08 | **SQL injection** through the `siteId` filter or any path that writes/reads the site | TB-1 reads, TB-6 | L/H | `siteId` filter is a bound parameter: `_text_filter` bounds it to 128 chars (`reads.py:384-397`; over-length → 400) and `_ITEM_LIST_CONDITIONS["site_id"] = "site_id = %s"` (`repository.py:562`) is composed as a parameter; the item and manual-task inserts use positional `%s` placeholders (`repository.py:224-235,1488,1780-1794`); hostile-filter sentinel test exists (`test_orchestration_security.py:967`) and is extended to `siteId` (V-4); the new helper performs no SQL | **Yes** — design §9, §3; repository verified |
| TM-BIND-09 | **Command/template injection**: site value interpreted as code, template or expression | TB-2 → TB-3 | L/H | No `eval`/`exec`/`subprocess` in the module (`rg` returned none); JSONata mappings are fixed registered expressions evaluated with the payload as **data** (site is a value, never part of the expression); the site is never a URL host and never logs; regex whitelist (TM-BIND-12) excludes quotes, spaces, delimiters | **Yes** — design §9; `invoke.py`/`expand.py` verified |
| TM-BIND-10 | **URL/parameter injection**: the site value is substituted into a query or path segment of the outbound call | TB-3 | L/M | Query/path substitution uses `quote(value, safe="")` (`invoke.py:485,534`); the fully-substituted URL is then validated by the SSRF guard with the host pinned to the registry entry (`invoke.py:263-277`); the site grammar excludes delimiter characters; the delivered `listWork` mapping puts `siteId` in a query param only | **Yes** — design §9 TB-3; code verified |
| TM-BIND-11 | A site supplied by a compromised upstream carries a secret or an over-long/structured payload | TB-2 | L/M | `validate_sample` runs unconditionally in `expand()` (`expand.py:137`) on every `Sample.of(sites_of(soi))` — regex `^[A-Za-z0-9._-]{1,64}$` (`:41`), ≤ 100 distinct sites (`MAX_SITES`, `:39,120-128`), unique; violation → `InvalidSampleError` → TMF 400 `InvalidSample` before any item row or outbox row exists (`plan_builder.py:423-425`, `commands.py:1062-1066`); ≤ 500 expanded items (`:163`) | **Yes** — design §1, §3, §11; code verified |
| TM-BIND-12 | An amendment rewrites or clears the site of an existing item (tampering with a stored fact) | TB-6 | L/M | Write-once: no `UPDATE` in `repository.py` names `site_id` (verified: `rg -U "UPDATE orchestration_plan_item[^;]*site_id"` → no match; same for manual task); `_run_amend` refreshes only `input_fingerprint`/`input_values`; duplicate build/revision return the original (`UNIQUE (service_order_id)`, revision CAS `last_applied_revision_ref`) and write nothing; no back-fill path exists | **Yes** — design D2, §2, §3, §4, §5; code verified |
| TM-BIND-13 | The schema/type of a contract property is silently changed by the "description-only" edit | Contracts | L/M | Verified diff: 5 `description` edits only; no type, `required`, enum, `maxLength`, operation, channel, security scheme or version change | **Yes** — diff inspected at this stage |

### Repudiation

| ID | Threat | Element | L/I | Required mitigation | Covered? |
|---|---|---|---|---|---|
| TM-BIND-14 | No record of who changed a build input that affects the site, or of a no-site refusal | TB-6 | L/M | Delivered audit: `revisionAmended` old/new `input_values` (`siteId` = `site_of(soi)`) at `commands.py:1155-1165,1265-1278`; `stateChange` audit on fallout in the same transaction as the fallout task and `PlanItemFalloutEvent` (`item_execution.py:1972-2004`); events carry `correlationid`/`orderid`; `auditRecord` is read-only (405 on writes) | **Yes** — delivered; unchanged |
| TM-BIND-15 | Duplicate or redelivered trigger/revision produces a second, divergent site | TB-4, TB-6 | L/M | Powertools `Idempotency-Key` (DynamoDB, principal-scoped), `UNIQUE (service_order_id)` backstop, revision compare-and-set, coordinator dedupe on `eventId`, durable step idempotency key `<planItemId>-a<attempt>` | **Yes** — design D6; delivered |

### Information disclosure

| ID | Threat | Element | L/I | Required mitigation | Covered? |
|---|---|---|---|---|---|
| TM-BIND-16 | **IDOR / broken access control**: a customer project manager (or any unauthorized authenticated caller) reads a job, plan, manual task or the `siteId` filter and learns the site — cross-customer disclosure | TB-1 reads | M/H | Every orchestration read is gated by `viewOrchestrationData` **before any query** (`_authorize_view` at the top of each handler: `reads.py:768,795,817,856,915,941,967,987,1043`; `manual_tasks.py:241,270`); the Cedar permit is `orderOperations` or `integrationEngineer` only, `customerProjectManager` deliberately absent (`identity-stack.ts:371-378`); deny → TMF 403 with no data, VP outage → 503 fail-closed, audited; spec scenarios R3.9 and R5.3; new security tests (`tests/security/test_plan_item_sites.py`), existing `test_orchestration_security.py:294` | **Yes** — design §9, §11; code verified |
| TM-BIND-17 | The `siteId` filter becomes an enumeration oracle for unauthorized callers | TB-1 reads | L/M | The gate runs before the query (above): an unauthorized caller gets 403 and no count or rows; an authorized caller already reads every item, so the filter reveals nothing they could not read directly; the filter is bounded (≤ 128 chars) and parameterized | **Yes** — delivered authorization; no new row-level scoping needed |
| TM-BIND-18 | The site leaks into logs, error messages, events or persisted state as a secret | TB-1..TB-7 | L/C | The site is an identifier, **not a secret**; `plan_builder.py` has no logger; `commands.py` logs only `itemId`/`command`/`planId`/`failure` type (`:748-817,1030-1033`); the hub logs `systemId`/`operation`/`errorCode`/`targetHttpStatus` and never the response body (`invoke.py:550-565`); `assert_no_secrets` on the full event envelope (`events.py:420`), callback payloads, fallout payload, manual-task characteristics and `external_refs` (`item_execution.py:746,1002,1430,1880,1973`); the fallout `failureReason` is `_redact`ed (≤ 500 chars); secrets stay in Secrets Manager — the change reads none | **Yes** — design §9, §10; code verified; V-5 |
| TM-BIND-19 | Secrets in the outbound work request (new `siteId`/`siteRef`) | TB-3 | L/M | Payload shape unchanged; `siteId` is a validated identifier (`[A-Za-z0-9._-]{1,64}`), never a credential; target auth comes from the registry secret at the hub, never from the orchestration payload; `assert_no_secrets` before persisting `external_refs` (delivered) | **Yes** — design §9; see R-2 for the nonzero fail-closed interaction |
| TM-BIND-20 | **Prompt injection** through `siteId` in the orchestration agent's tool output (`GET /job`, `GET /processFlow/{id}`) | TB-U (agents/MCP) | L/M | No agent, prompt, MCP tool or eval is changed (design §7, proposal Impact); the site is upstream order data validated to a single 64-char token of `[A-Za-z0-9._-]` (no spaces, quotes, newlines, punctuation that could carry an instruction); tool output stays untrusted data per AGENTS §2.5; no side-effecting tool change | **Yes** — design §7; grammar-constrained; agents unchanged |
| TM-BIND-21 | Data in durable step results / execution history | TB-6 | L/L | `load-context` returns `site_id` (`item_execution.py:518`) — order data, same class as the delivered `serviceOrderItemId`/`serviceCharacteristic` mapped payload; no secret or PII; durable history is a private AWS resource | **Yes** — accepted classification; see R-4 |

### Denial of service

| ID | Threat | Element | L/I | Required mitigation | Covered? |
|---|---|---|---|---|---|
| TM-BIND-22 | `GET /job?siteId=` now matches rows and scans `orchestration_plan_item` without a `site_id` index | TB-1, TB-6 | L/L | Delivered predicate `site_id = %s` on a typed column; paging (`offset`/`limit`, TMF630) bounds result size; only `orderOperations`/`integrationEngineer` reach it; showcase volumes (≤ 500 items/plan, `MAX_EXPANDED_ITEMS`); no new index required (design §3, NFRs) | **Yes** — carried as R-1; measure in the inherited perf run |
| TM-BIND-23 | A crafted order with multi-site or no-site service order items produces fallout tasks on every invocation — fallout flood / cost amplification | TB-3, TB-1 commands | L/M | By design D5 the items are built and fail visibly at the vendor: `target-4xx`, `retryable: false` (`domain.py:44,57-63`), straight to `_handle_fallout` (no automatic retry loop); one open fallout task per item (partial unique index, `repository.py:1774-1777`); operator-driven retry repeats once per attempt; attacker must hold `orchestrationCommand`; bounded by 500 items/pattern (`expand.py:163`) and API/function throttles | **Yes** — design D5, §11; see R-3 |
| TM-BIND-24 | Upstream supplies an unbounded site list / pattern explosion | TB-2 | L/M | `MAX_SITES = 100`, unique, ≤ 64 chars, `MAX_EXPANDED_ITEMS = 500`; violating → 400 `InvalidSample` before any row (`expand.py:39-41,120-128,163`) | **Yes** — delivered expander; unchanged |
| TM-BIND-25 | A hostile `siteId` filter value is over-long or malformed | TB-1 | L/L | `_text_filter` rejects > 128 chars with 400 (`reads.py:384-397`); bound parameter | **Yes** — delivered |

### Elevation of privilege

| ID | Threat | Element | L/I | Required mitigation | Covered? |
|---|---|---|---|---|---|
| TM-BIND-26 | The change widens IAM or Cedar permissions (a function gains a new grant; a role gains access to sites) | TB-6, TB-1 | L/H | **No CDK diff**: no stack, IAM policy, Cedar policy, secret, parameter, queue or schedule change (`git diff 8e2f56b6 -- infra` empty; design D8, §9); existing per-function grants suffice (design §9 table, `orchestration-stack.ts`); `cdk-nag` stays clean (deploy-stage check V-12) | **Yes** — design §9; verified no infra change in the tree |
| TM-BIND-27 | The site value widens access to anything (a new endpoint, filter bypass, or host selection) | TB-1, TB-3 | L/M | No new endpoint or filter; the hub target is the pinned registered system from capability routing (`resolved_system_id`, stored at build), not from payload data — `siteId` cannot select a host; SSRF guard host-pins to the registry entry | **Yes** — design §9; `invoke.py:263-277` verified |
| TM-BIND-28 | The operator-run demo script escalates privileges (admin token) or leaks credentials | TB-7 | L/M | The new checks are read-only on the plan read (`GET /processFlow/{id}`, `_plan_jobs`) — no new API call, no mutation, no direct DSQL; secrets read at runtime in memory and never printed; request count budget unchanged | **Yes** — design §13, board m-5531; demo threat model (accepted residual for the harness) |

---

## 5. Galaxy-specific and common checks (AGENTS.md §8.6)

| Check | Result | Evidence |
|---|---|---|
| **SSRF via registry URLs** | **Covered** | Unchanged: hub registry `baseUrl` https-only + save-time SSRF validation; every invoke validates the **fully-substituted** URL against the registered host and blocks private/loopback/link-local/169.254.169.254/reserved/multicast (`ssrf.py:99-166,194`; `invoke.py:263-277`). The site only rides as a payload value; the target host is never derived from it. No new outbound host |
| **Callback spoofing and replay** | **Covered** | Hub callback receiver: HMAC-SHA256 over `<timestamp>.<raw body>`, `compare_digest`, 5-minute replay window (`receiver.py:49,95-135`); OAuth bearer verified pinned to the registered host through the SSRF guard, no user-token fallback. The change adds no callback endpoint, field or signing path |
| **IDOR and tenant isolation** | **Covered** | `viewOrchestrationData` permit excludes `customerProjectManager` (`identity-stack.ts:371-378`); the Cedar gate runs before every query; 403 with no site/item/plan data (spec R3.9, R5.3; existing test `test_orchestration_security.py:294`). No per-customer key exists on orchestration plans; the role is the boundary, unchanged (R-7) |
| **Injection: SQL** | **Covered** | Bound parameters only (`repository.py:224-235,562,1488,1780-1794`); `_text_filter` length-bounded; hostile-filter sentinel test extended to `siteId` (V-4). No f-string/concatenated SQL in the changed modules |
| **Injection: command / code** | **Covered** | No `eval`/`exec`/`subprocess`/`shell=True` in `services/orchestration/src/orchestration/*.py`; the new helper is pure string comparison |
| **Injection: template / expression** | **Covered** | JSONata mappings are fixed registered expressions; the site is a value, never part of an expression; no mapping change (design D3) |
| **Injection: prompt** | **Covered (bounded)** | Site in the orchestration agent tool output is a 64-char `[A-Za-z0-9._-]` token from order data; tool output is untrusted input per AGENTS §2.5; agents, prompts, MCP tools and evals unchanged (design §7) |
| **Secrets in logs, events or persisted state** | **Covered** | Site is not a secret; no new logging emits it (`plan_builder` has no logger; `commands` logs ids/failure type only); `assert_no_secrets` over the full outbox envelope (`events.py:420`) and before persisting external refs / fallout payloads / manual-task characteristics; secrets only in Secrets Manager — none read or created here |
| **Mass assignment** | **Covered** | Closed Pydantic command payloads `extra="forbid"` (`commands.py:110,118,126,134`) → 400 naming the key; site derived server-side only; existing mass-assignment security test unchanged and passing path |
| **Unsafe deserialization** | **Covered** | JSON bodies parsed by closed Pydantic models; JSON columns are `json.dumps` output; no pickle/yaml/`eval` on untrusted data in the changed paths |
| **Replay safety of retried messages** | **Covered** | Idempotency keys (principal-scoped Powertools), `UNIQUE (service_order_id)`, revision CAS, coordinator dedupe on `eventId`, durable step key `<planItemId>-a<attempt>` (+`-r<reentry>`); hub correlates the same key per attempt; duplicate trigger/revision return the original and write nothing; operator retry is attempt+1 with a new key and repeats the vendor refusal once (no loop) (design D6, §11; `item_execution.py:1859-1868`) |
| **Least-privilege infrastructure** | **Covered** | No CDK diff, no new statement; existing per-function grants are sufficient (design §9 table; `orchestration-stack.ts` grants verified present: `SendDurableExecutionCallback*` only to router/coordinator on the plan-item resource, no `events:PutEvents` at `:483,:670`, `verifiedpermissions:IsAuthorized` at `:432` on the policy store ARN) |
| **Frontend** | **N/A** | No UI change (`apps/studio`, `apps/project-portal` unchanged); no token storage or HTML injection touched |

---

## 6. New mitigations needed

**None.** The design (HLD Security + Detailed design §1–§14) already covers every required mitigation for this
change, with the following evidence:

1. **No new trust boundary or entry point.** The change adds no route, event, channel, callback, mapping, connector,
   tool, screen, AWS resource or credential (proposal Impact; design D3, D8; verified no `infra/` or service diff
   beyond the two description-only contract files in the tree).
2. **One new data flow, every hop gated by a delivered control.** Untrusted upstream `service.place` →
   `validate_sample` regex whitelist (`expand.py:41,120-128,137`) → bound-parameter `INSERT` (`repository.py:224-235,1488`)
   → authorized reads and events gated by `viewOrchestrationData` (`reads.py:262` and handlers) with
   `assert_no_secrets` on the envelope (`events.py:420`) → hub `POST /invoke` behind the SSRF guard and `quote(...)`
   substitution (`invoke.py:263-277,485,534`) → vendor 400 on a missing site becomes visible fallout via the
   non-retryable path (`domain.py:44,57-63`; `item_execution.py:1949-2005`).
3. **Write-once is enforced by the schema access pattern**, not by hope: `insert_item` is the only writer of
   `site_id`; no `UPDATE` names it (verified by `rg -U` on `repository.py`); duplicate paths write nothing.
4. **Authorization is unchanged and already excludes the PM persona** from all orchestration reads
   (`identity-stack.ts:371-378`; spec scenarios R3.9/R5.3; existing security test).

Any design change that would instead introduce a new endpoint, a caller-supplied site, a mapping change, an IAM grant
or a rewrite/back-fill of stored rows would require a new review; none is in this design.

---

## 7. Residual risks (accepted, documented, no code change required)

| ID | Residual risk | Classification | Justification / bound | Verification |
|---|---|---|---|---|
| **R-1** | No index on `orchestration_plan_item.site_id`; the `GET /job?siteId=` collection filter now matches rows and can scan plan items | Low (availability) | Delivered predicate on a typed column (AGENTS §8.4 forbids `jsonb` filtering, not typed columns); TMF630 paging bounds results; only authorized roles reach it; showcase volumes (≤ 500 items/plan). Design §3 records the deliberate no-index decision | Measure in the inherited `perf` run (NFR table); no new index in this change |
| **R-2** | `assert_no_secrets` is not applied to the outbound `POST /invoke` payload, as delivered; only `external_refs`/callbacks/fallout/manual-task characteristics are guarded. A synthetic site id matching a secret-value pattern (e.g. a 20-char `AKIA…`/`ASIA…` or a 40-char base64-alphabet token) would trip the fail-closed guard on the **event envelope** and block the write | Low (availability, fail-closed) | Fail-closed is the safe direction (no disclosure); the site grammar and the order's own data make an accidental match negligible; the 64-char bound limits inputs. No secret can enter through `siteId` (it is a `service.place` id) | Optional unit test (ADV-1): a sentinel secret-shaped site id causes `assert_no_secrets` to raise and the write to fail closed (documents the availability edge, no code change) |
| **R-3** | An order whose service order items name several sites or none produces plan items with no site that fail at Cosmos/OSO into fallout on every invocation and every operator retry (fallout tasks, events, Lambda/hub calls per item) | Low (operational noise / cost) | By design D5 — visible, not silent; operator-driven retry (no automatic loop); attacker needs `orchestrationCommand`; bounded by 500 items/plan and API/function throttles; no customer data is invented or leaked | V-8 (no-site leg: vendor 400 → non-retryable → one fallout task, no loop) |
| **R-4** | `site_id` is persisted in durable execution step results (`load-context`) and execution history | Low (confidentiality) | Order data (customer site identifier), not a secret and not PII; the same class as the delivered `serviceOrderItemId`/`serviceCharacteristic` mapped payload; durable history is a private AWS resource | Covered by the event/step-result classification in §2; no additional control needed |
| **R-5** | Role model grants `orderOperations`/`integrationEngineer` read of every order's plans, so their site ids are visible to those roles | Low (confidentiality) | Delivered authorization (TM-ORCH-01/TM-ORCH-23 resolved by `viewOrchestrationData`); orchestration plans carry no customer row key; PM sees only assigned customers through project-management projections; this change widens nothing | Existing Cedar tests `test_orchestration_security.py:1273-1279`; R3.9/R5.3 |
| **R-6** | The dry-run preview still shows `siteId` null on non-fan-out items while the real plan records a site | Low (integrity clarity) | Deliberate spec decision (D4, ADR-0053); structural parity in `expand()` preserved; documented in the new `docs/demo/bind-plan-items-to-their-site.md` | R4.3/R4.4 contract scenarios |
| **R-7** | A site id may be `.`, `..` or contain dots/hyphens (allowed by `^[A-Za-z0-9._-]{1,64}$`) | Low (integrity) | No current mapping places `siteId` in a URL **path** (delivered demo mapping puts it in the body and in `queryParams`, where `quote(value, safe="")` percent-encodes it and the SSRF guard validates the fully-substituted URL); the charset excludes `/`, `\`, `?`, `#`, `:` and control chars; a future path-param mapping would still be quoted (`invoke.py:534`) | V-7 (hub query-substitution encoding); no code change |

---

## 8. Security verification items carried to build / test / review

| ID | Verification item | Level | Owner |
|---|---|---|---|
| **V-1** | **PM (unauthorized) learns no site (R3.9, R5.3, R3.1-adjacent):** a `customerProjectManager`-role caller gets 403 TMF `Error` with **no** `siteId`, item or plan data on `GET /job/{id}`, `GET /job?siteId=site-a`, `GET /processFlow/{id}`, `GET /processFlow/{id}/job`, `GET /manualTask/{id}`, `GET /processFlow?fields=siteId`; assert the Cedar decision call names `viewOrchestrationData` and the fake DSQL executed **no** statement (gate before query) | `tests/security/test_plan_item_sites.py` (+ existing `test_orchestration_security.py`) | test-engineer |
| **V-2** | **Hostile/invalid site refused before any row:** place values with SQL metacharacters (`x'; DROP TABLE orchestration_plan; --`), URL metacharacters (`https://169.254.169.254/`, `site=1&x=2`), path traversals (`../../etc`, `..`), spaces/quotes, > 64 chars, or > 100 distinct sites all fail with 400 TMF `InvalidSample`; assert **zero** `orchestration_plan`/`orchestration_plan_item`/outbox statements executed | `tests/security/test_plan_item_sites.py` (contract/WSGI harness) | test-engineer |
| **V-3** | **Binding is pure and never unvalidated:** unit test that `bind_item_site` returns a new `PlanItem` (input unchanged), that its result is either the expander branch site or an element of `sites_of(soi)`, and that every path that stores a site ran `expand()`/`validate_sample` first (the returned value matches `^[A-Za-z0-9._-]{1,64}$`) | `services/orchestration/tests/test_plan_builder.py`, `test_commands.py` | test-engineer / backend-developer |
| **V-4** | **SQL injection through `siteId` filter:** extend the existing hostile-filter sentinel test (`test_orchestration_security.py:967`) to `GET /job?siteId=<hostile>` and `GET /processFlow/{id}/job?siteId=<hostile>`; assert the hostile text never appears in recorded SQL text and is passed as a parameter (or rejected 400); assert an over-length `siteId` (> 128 chars) is 400 | `tests/security/test_orchestration_security.py` / `test_plan_item_sites.py` | test-engineer |
| **V-5** | **No site value in logs; no secrets in payloads/events:** capture structured log records during build and amendment and assert no record's message or `extra` contains the sentinel site string (and no M2M secret/ARN/AWS key appears); assert the outbound `/invoke` payload and the four site-declaring event envelopes carry no secret-shaped value (sentinel `assert_no_secrets` path) | `tests/security/test_plan_item_sites.py`, `services/orchestration/tests/test_events.py` | test-engineer |
| **V-6** | **Contract auth/integrity unchanged:** the description-only edit changed no security scheme, operation, parameter, `required`, type or version; run the asyncapi contract test and the orchestration contract subset; assert every operation still declares the delivered `security` | `tests/contract/test_orchestration_asyncapi.py`, `test_orchestration_contract.py` | test-engineer |
| **V-7** | **Outbound mapping stays data-only and encoded:** with a site `site-a`, the mapped body carries `siteRef: site-a` and the `listWork` query is `siteRef=site-a` with the host still the registered simulator host; assert the substituted URL passes the SSRF guard and that a value needing encoding is quoted (`quote(value, safe="")`); the hub receives no new systemId/operation derived from payload data | `tests/integration/test_plan_item_sites.py`, `tests/security/test_plan_item_sites.py` | test-engineer |
| **V-8** | **No-site refusal path (R3.8, R-3):** hub returns `failed` with `{code: "target-4xx", retryable: false}` → item becomes `fallout`, exactly one open fallout task whose `failureReason` is the redacted message (≤ 500 chars, no secret shape), `PlanItemFalloutEvent` with **no** `siteId`, audit row; assert the durable step does **not** retry on this code; operator `retry` repeats once (attempt+1, new idempotency key) and returns to fallout — no loop | `services/orchestration/tests/workflows/test_item_execution.py`, `tests/integration/test_plan_item_sites.py` | test-engineer |
| **V-9** | **Write-once:** assert the fake DSQL records **no** `UPDATE` whose text names `site_id` across build, in-place amendment, duplicate trigger, duplicate revision and fallout retry; assert the stored site of an existing item is unchanged after an in-place amendment while `revisionAmended` audit old/new `inputValues.siteId` records the change | `services/orchestration/tests/test_commands.py`, `tests/integration/test_plan_item_sites.py` | test-engineer |
| **V-10** | **Event payload discipline:** the four site-declaring events carry `siteId` when stored and omit it when null; `PlanItemFalloutEvent`, `PlanJeopardy*`, `PlanMilestoneReachedEvent`, `OrchestrationPlan*StateChangeEvent` never carry `siteId`; envelope `type`/`source`/`subject`/`orderid`/`correlationid` unchanged; envelope passes `assert_no_secrets` | `services/orchestration/tests/test_events.py`, `tests/contract/test_plan_item_sites.py` | test-engineer |
| **V-11** | **Mass assignment:** a command body carrying `siteId` (or any unknown key) is 400 naming the key, stores nothing and writes no outbox row (extends `test_orchestration_security.py:1029` to the trigger and amendment payloads) | `tests/security/test_orchestration_security.py` / `test_plan_item_sites.py` | test-engineer |
| **V-12** | **No IAM/boundary change at deploy:** `git diff 8e2f56b6 -- infra` empty for this change; no new secret/parameter/queue/schedule; `cdk-nag` clean at synth (deploy stage); no Cedar policy or role file changed | deploy stage / build review | devops-engineer / code-reviewer |

---

## 9. Advisory observations (non-actionable, no verdict impact)

- **ADV-1 — fail-closed edge on a secret-shaped site id (R-2):** an optional unit test asserting that a site id
  matching a `SECRET_VALUE_PATTERNS` shape trips `assert_no_secrets` on the event envelope and fails the write closed
  documents the availability edge. No code change: fail-closed is the safe direction and the site grammar makes a
  match negligible. Owner if desired: test-engineer.
- **ADV-2 — helper validation coupling (V-3):** `bound_site` returns `sites_of(soi)[0]` without re-validating; the
  safety argument is that `expand()`/`validate_sample` ran first on the same list. A unit test pinning that coupling
  (or a short docstring note on `bound_site` that the caller must have expanded the item with `Sample.of(sites_of(soi))`)
  keeps a future call site from bypassing validation. Owner if desired: technical-designer / backend-developer (docs only).
- **ADV-3 — generated client comment parity:** `packages/api-clients/src/generated/orchestration.ts` repeats the
  contract descriptions as comments; it is outside row 10's writes (proposal A7, board m-5532) and carries no
  behavioural security impact. Director's write-scope decision, unchanged from the LLD.

---

## 10. Verdict

**PASS.** The detailed design covers every required mitigation for the change; no blocker or major finding is open
and no new mitigation is required (design §9 and §6 above). The single new data flow — the service order item's site
bound at item creation — is constrained to a validated identifier by the delivered expander, stored once through a
bound-parameter `INSERT` that no `UPDATE` ever rewrites, read only behind the fail-closed `viewOrchestrationData`
Cedar gate that excludes the customer project manager, carried on the four events that already declare it under the
unchanged envelope secret guard, and sent to a registered external system only through the unchanged hub SSRF guard
and URL-encoded mapping. The unchanged preview/dry-run surfaces and residual risks R-1…R-7 are accepted and bounded;
verification items V-1…V-12 are carried to build, test and review. No board challenge or red-flag thread is raised by
this threat model; one non-actionable advisory message is posted to the technical designer.

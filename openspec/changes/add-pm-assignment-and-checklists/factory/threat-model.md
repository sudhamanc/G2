# Threat Model — add-pm-assignment-and-checklists

Stage: threat-model · Agent: security-reviewer · Baseline: AGENTS.md §7, §8.6 · ADR-0024
Inputs reviewed: proposal.md, design.md (HLD D1–D13 + LLD 14 subsections), specs/{project-management, identity-access, project-portal}, contracts/openapi/{project-management 1.3.0, identity-access 1.1.0}, contracts/asyncapi/project-management.yaml 1.2.0, ADR-0024, board m-1641/m-1643/m-1527/m-1529/m-1530.
Findings posted to board: **m-1653 (TM-1), m-1654 (TM-2), m-1655 (TM-3), m-1656 (TM-4), m-1657 (TM-5)**.

## 1. Assets and data classification

| Asset | Where | Classification | Notes |
|---|---|---|---|
| Customer references (`customer_external_id`) on projects, queue entries, events | DSQL `project_customer_project`, `unassignedQueue`, event payloads | Internal business data | Queue is cross-customer **by design** (ADR-0024 decision 5) — an accepted disclosure to the PM community, not a leak |
| Project/task/checklist state, ownership, readiness | DSQL `project_*` tables | Internal business data | No PII beyond actor identity (user ids, Cognito subs) |
| Actor identities in `project_assignment_history`, `project_task_action`, checklist `completed_by_user_id`, event payloads (`actorUserId`, `completedByUserId`) | DSQL + EventBridge + AppSync | Internal — personnel-adjacent (who works on what) | Moderate sensitivity if broadcast beyond authorized viewers → drives TM-1 (per-user channel auth) |
| Bypass `reason` free text | `project_task_action.reason`, API responses | User-supplied text | Stored-XSS vector at render time (portal, agent chat) — React escaping + agent "render, never execute" rule; code-review check |
| Evidence reference on acceptance (`evidence_reference`) | `project_customer_acceptance` | User-supplied string | **Never fetched** in this change (#16 owns document access) — no SSRF surface; must stay unfetched (code-review check) |
| Supervision topology (`identity_program_assignment`) | identity-access DSQL | Internal | Admin-only CRUD, decision-time, audited (`write_audit_entry` same txn) |
| Credentials / model API keys | — | — | **No new secrets**; no outbound calls; events/logs carry correlation ids, never tokens |
| Assignment rules & checklist templates (future-behavior config) | `project_assignment_rule`, `project_checklist_template*` | Integrity-critical config | A bad rule/template silently redirects ALL future assignments/gates — see TM-3 (scope) and TM-5 (audit) |

## 2. Trust boundaries and entry points

| # | Boundary / entry point | AuthN | AuthZ | Change surface |
|---|---|---|---|---|
| B1 | Internet → API Gateway HTTP API, all new routes (`/unassignedQueue`, claim/assign/transfer, `readyForExecution`, task recall/bypass/transfer, checklist CRUD+complete, `projectAcceptance`, `overdueTask`, `myFollowUps`, `projectAssignmentRule` CRUD) | Cognito JWT (401 without); existing | Cedar fail-closed (403 deny / 503 no-decision); new `manageProjectAssignment` + `UnassignedQueue` resource type (ADR-0024) | New routes join the delivered router Lambda — no new function URL |
| B2 | Order-feed consumer (SQS, product-ordering accepted event) | Service (queue policy) | n/a (system path) | Rule evaluation + conditional assign **after** creation txn commits; idempotent on event id |
| B3 | project-management → DSQL | IAM (DSQL connector) | Table grants: SELECT/INSERT/UPDATE as used, **no DELETE** on append-only tables; acceptance SELECT/INSERT only | 8 new tables + 2 ALTERed columns |
| B4 | project-management → EventBridge bus (outbox) → SQS → **AppSync Events bridge** | API key (publish-side, Lambda only) | — | 3 new event types; bridge routes to `/projects/{projectId}` and **new `/users/{userId}/followups`** — **subscription-side auth not pinned in the LLD → TM-1 (m-1653)** |
| B5 | Portal (browser) → AppSync subscription | **Gap: not pinned** | — | See TM-1 |
| B6 | Portal → REST (all B1 routes) | Cognito PKCE, in-memory token | Same Cedar as B1 | Role-gated routes are convenience only; API 403 is enforcement (design D12) |
| B7 | Agent (project-status) → MCP tools → AgentCore Gateway → B1 routes | **Caller's own Cognito token** propagated (no service-account bypass) | Same Cedar per call; side-effecting tools require explicit confirmation turn; tool output = untrusted content | 12 tools; evals pin out-of-scope refusal, read-only-role refusal |
| B8 | identity-access admin API → `programAssignment` | Cognito JWT | **Admin-only** (contract + LLD), idempotent, `write_audit_entry` same txn | New supervision table |
| Callbacks / webhooks | — | — | — | **None in this change** (no inbound callbacks; no callback-auth surface) |
| Outbound calls / SSRF | — | — | — | **None** (evidence refs are inert strings); SSRF guard not engaged |
| DLQ / replay | order-feed SQS DLQ; idempotency table | — | — | No new queues; redelivery safe (event dedupe + find-or-create + conditional assign) |

## 3. STRIDE table

Likelihood/impact at showcase scale; "Design covers?" cites the design/ADR/contract.

| # | Threat | STRIDE | Affected element | L/I | Required mitigation | Design covers? |
|---|---|---|---|---|---|---|
| S1 | Two PMs claim concurrently → double owner / double history row / double event | T (repudiation via divergent history) + I | `project_customer_project` claim txn | M/L | Conditional `UPDATE … WHERE owner_user_id IS NULL` **is** the invariant; OCC `40001` → jittered whole-txn retry → re-evaluate → loser 409 `AlreadyClaimed`; history+outbox in the winner's same txn | **Yes** — D1, LLD Workflows + OCC hot spots; smoke test "one 200, one 409, one history row" in test hooks |
| S2 | Claim double-applied via idempotency replay or DLQ redelivery | R | claim/assign/transfer commands, order-feed consumer | M/L | Principal-scoped `Idempotency-Key` replays return the original result without re-running the txn; consumer dedupes on event id; conditional assign on redelivery matches 0 rows once owned | **Yes** — LLD handler contract + Integration; idempotent-replay test in test hooks |
| S3 | Loser's 409 path leaks data (loser learns project state it shouldn't) | I | claim loser path | L/L | Loser is an authorized queue holder (PM/PGM/admin) — the queue already lists the project; `AlreadyClaimed` discloses only that ownership changed, which the live queue reveals anyway. Non-queue roles never reach the txn (403 before it) | **Yes — accepted**; verified, no action |
| S4 | Forged/stale claim overwrites an existing owner | S + T | claim/assign/transfer | L/M | WHERE clause rejects (claim matches 0 rows on owned project); assign/transfer carry `previousOwner` read in-txn + `state='active'`; `ownerUserId` is `readOnly` in the contract — PATCH cannot set it | **Yes** — D1, contracts L5182–5190 (`readOnly: true`, "never through PATCH") |
| S5 | Rule abused to mis-assign future projects platform-wide (PGM maintenance unscoped) | E + I | `projectAssignmentRule` CRUD, rule evaluation | M/M | Scope PGM rule maintenance to supervised-coverage customers and supervised-PM targets (admin unscoped) | **NO — TM-3 (m-1655), major → technical-designer** |
| S6 | Rule assigns a project to a PM who cannot read/manage it (target-coverage gap: claim/assign/rule validate "active PM" only, reads are `assignedCustomers`-scoped) | I (availability, fail-closed) + E (capture into dead-end ownership) | claim/assign/transfer/rule targets vs read/manage permits | M/M | Validate target holds a customer assignment covering the project's customer (400 `InvalidTarget`), or make ownership an access key (ADR-0024 change) | **NO — TM-2 (m-1654), major → technical-designer** (solution-architect if OPTION B) |
| S7 | Fail-safe rule path hides systematic mis-assignment (silent skips) | I (availability) | rule evaluation steps 2–4 | M/L | Post-commit evaluation; any failure → `assignment_rule_skipped(reason)` metric + log; unassigned queue is the visible recovery path; SQS redelivery covers crash-before-ack; OCC exhaustion → unassigned (never partial) | **Yes — accepted** (metric dimensions pinned in Configuration); alarm deferred to #17 by design |
| S8 | `internalReadOnly` mutates via any new endpoint (claim/assign/transfer/task actions/checklist/ready/close/rules) | E | every mutating route + Cedar permits | M/M | Deny-by-absence: no mutation permit (`manageProjectData`, `manageProjectAssignment`, future actions) lists the role → fail-closed default-deny → 403; queue permit also excludes it (spec) | **Yes** — ADR-0024 decision 6, D11; property tested against real Cedar (test hooks: "read-only refusal matrix, every mutating endpoint → 403"). **Residual:** every future mutation action must remember NOT to list the role — deny-by-absence fails safe only while someone adds permits correctly; keep in code-review checklist |
| S9 | PGM reads unassigned/other-customer data beyond oversight intent | I | `assignedCustomers` union (supervised PMs' customers) | L/M | Union is derived **only** from `identity_program_assignment` rows + those PMs' `identity_customer_assignment` rows; a project whose customer no supervised PM covers is denied; unassignment revokes next decision | **Yes** — ADR-0024 decision 3, verified: no path grants a PGM a customer outside the union. Edge noted under S6: PGM's manage clause (`supervisedPMs.contains(targetOwner)`) omits the customer check the owner clause has — harmless today (PGM manages only via owners it supervises) but should be made uniform when TM-2 is resolved |
| S10 | Gate 409 `openItems[]` leaks other customers' checklist content | I | `readyForExecution` / close-gate error bodies | L/M | Authorization precedes the gate (LLD envelope step 4 before step 5): an unauthorized caller gets 403 and never the body; only the project's owner/PGM/admin see its items | **Yes** — design.md Security "Gate integrity" + envelope order; verified against contract (`GateConflictError` only on authorized paths) |
| S11 | Bypass skips a mandatory gate | E | checklist gates vs task bypass | L/M | Bypass applies to **tasks** only; gates count **checklist items**, which have no bypass action (only `open → complete`, completions never overwritten) | **Yes** — D4/D5/D6; structurally impossible; keep as a test hook |
| S12 | Task-action log tampered with (recall/bypass/transfer erased or altered) | T + R | `project_task_action`, `project_assignment_history`, delivered `transitions` | L/M | Append-only by grant (no DELETE on these tables) + no UPDATE path in code; audit gap coverage deferred to #18 (entity audit trail) | **Partially — TM-5 (m-1657), minor → technical-designer** for rule/template CRUD audit; the task/project logs themselves are covered |
| S13 | Cross-user notification leak via AppSync channels | I | `/users/{userId}/followups` (new), `/projects/{projectId}` (delivered) | M/M | Per-user subscription auth: Cognito JWT / Lambda authorizer verifying token `sub` == path `{userId}`; shared events API key stays publish-side (Lambda) only — the requirement pinned by notification-service TM-6 when AppSync wiring lands | **NO — TM-1 (m-1653), major → technical-designer** (channel naming pinned, subscription auth not) |
| S14 | Prompt injection via tool outputs (task titles, bypass reasons, evidence refs) steering the agent into side-effecting tools | E | project-status agent + 12 MCP tools | M/M | Tool output = untrusted content, agent renders never executes; side-effecting tools require explicit confirmation turn + per-user VP check; caller's own token propagated (no service bypass); eval cases pin out-of-scope refusal + read-only-role refusal | **Yes** — LLD MCP section + 5 eval cases; verify at code review (agent wiring lives in `ai-agents`) |
| S15 | Stored XSS via bypass `reason` / checklist labels / evidence ref rendered in portal or agent chat | X | portal views, AgentChatPanel | L/M | React escaping by default; no `dangerouslySetInnerHTML` on these fields; agent renders text only | **Design silent — code-review check** (frontend-developer owns at build); noted in §4 |
| S16 | Existence oracle: 404 (before Cedar) vs 403 lets an unauthorized caller probe project/task ids | I | common command envelope step 3→4 | L/L | UUIDs unguessable; queue ids disclosed to scoped holders anyway — low residual | **Partially — TM-4 (m-1656), minor → technical-designer** (document or align) |
| S17 | Mass assignment: PATCH sets `ownerUserId`/`executionReadiness`, or unknown fields on new commands | T + E | `patchCustomerProject`, all new command bodies | M/L | `ownerUserId`/`executionReadiness` are `readOnly: true` in the contract ("never through PATCH"); closed payloads (`additionalProperties: false`) on all new commands; `fields=` enums reject unknown attributes | **Yes** — contracts L5182–5190; LLD Input validation |
| S18 | Acceptance record altered/deleted after capture | T + R | `project_customer_acceptance` | L/M | No UPDATE/DELETE statement anywhere; only write is the INSERT in the acceptance-item completion txn; PATCH/DELETE routes declared and always 409 `ImmutableRecord`; unique-per-project index | **Yes** — D7, contract `patch/deleteProjectAcceptance` |
| S19 | Overdue/follow-ups derivation returns another user's/PM's data | I | `listOverdueTask`, `listMyFollowUps` | M/M | Handler-side scoping after the Cedar role permit: PM → owned projects; PGM → `supervised_pm_ids` (same decision-time resolution); admin/read-only → all (read-only's all-read is the spec's intent); follow-ups are `owner = caller` by construction | **Yes** — D8/D9, LLD derivations; parameterized per-role scoping matrix in test hooks. m-1529(2) interpretation (owned-projects reading) pending product — one-predicate change either way, not a security delta |
| S20 | Secrets leak via events/logs/step results | I | outbox events, structured logs | L/M | No new secrets; payloads carry ids + actor subs + correlation ids only; no durable steps in this change (plain Lambdas) so no step-result surface | **Yes** — LLD Security "Secrets"; code-review grep at review stage |
| S21 | Closed-project mutation sneaks through a new endpoint | E | closed-project guard | M/L | Uniform domain precondition on **every** mutation endpoint, after Cedar; parameterized test over all mutation endpoints | **Yes** — D6, test hooks |
| S22 | Checklist-item double completion double-counts / double-events | I | completion txn | L/L | Conditional `state='open'` update; loser sees complete → idempotent 200 no-op, **no second event** | **Yes** — OCC hot spots table |
| S23 | Rule/template config injected via SQL (expression grammars, JSONata) | I | rule conditions, template items | L/– | No expression engine: rules are typed columns only (`customer_external_id`, never jsonb predicates); parameterized SQL only | **Yes** — M05 comment "the grammar is not a query engine"; §8.4 |

## 4. Galaxy-specific checks

| Check | Applies? | Result |
|---|---|---|
| SSRF via registry URLs | No outbound calls in this change | **N/A** — `evidence_reference` is an inert string, never fetched (#16 owns document access). Code-review check: no future fetch path; keep as-is |
| Callback spoofing (HMAC/OAuth, replay) | No inbound callbacks | **N/A** — no callback endpoints introduced |
| IDOR (PM sees only assigned customers, VP-enforced) | Yes | **Covered with one gap**: reads/management are `assignedCustomers`-scoped (delivered permits unchanged), but claim/assign/rule targets are validated as "active PM" only → ownership can outrun the customer scope (TM-2, S6). Queue cross-customer visibility is by design (ADR-0024 decision 5) |
| Prompt injection via tool outputs/documents; tool overreach | Yes (12 MCP tools) | **Covered** — caller-token propagation (no service bypass), untrusted-content rule, confirmation turn for side-effecting tools, 5 eval cases incl. read-only refusal. Verify at code review |
| Secrets in step results / logs / events | No durable steps; no new secrets | **Covered** — payloads carry ids/actors/correlation ids only; no tokens. `git grep` secret sweep at code-review stage |
| Mass assignment in TMF PATCH | Yes | **Covered** — `ownerUserId`/`executionReadiness` `readOnly: true`; closed payloads; delivery PATCH gains only a documented gate note |
| DLQ replay safety (idempotency) | Yes (order-feed consumer) | **Covered** — event-id dedupe + find-or-create + conditional assign; no new queues; redelivery cannot double-assign |
| cdk-nag / IAM least privilege | Yes (additive grants) | **Design-level OK** — no new roles; grants: SELECT/INSERT/UPDATE as used, no DELETE on append-only tables, acceptance SELECT/INSERT only. Verify `npx cdk synth` + cdk-nag at code review (devops) |
| Frontend token handling | Yes (portal) | Inherited delivered pattern (in-memory tokens, PKCE); new risk is the AppSync subscription side → TM-1 |
| Dependency audits | n/a at threat-model stage | Run `npm audit --omit=dev` / `pip-audit` at code review |

## 5. Focus-area verdicts (handoff FOCUS 1–8)

1. **OCC conditional claims (S1–S4):** sound. The conditional `UPDATE … WHERE` is the invariant; exactly-one-winner by construction; idempotency replays don't re-run the txn; the loser path discloses nothing beyond what the live queue already shows. **PASS.**
2. **Fail-safe rule-based auto-assignment (S5–S7):** the fail-safe mechanics are sound (post-commit, metric + queue recovery, redelivery-safe). Two authorization gaps: PGM rule maintenance is unscoped (**TM-3, major**) and rule targets aren't checked for customer coverage (**TM-2, major**, shared with claim/assign). **GAPS.**
3. **Cedar roles (S8–S9):** `internalReadOnly` cannot mutate — deny-by-absence over every mutation permit, fail-closed, spec-scenario-tested against real Cedar; residual note: future mutation permits must keep the role out (code-review checklist). PGMs cannot read beyond their supervised PMs' customer union. **PASS** (with the S6 uniformity note folded into TM-2).
4. **Checklist-gate leakage (S10–S11):** no cross-customer leak — authorization precedes the gate, so `openItems[]` reaches only the project's owner/PGM/admin; bypass cannot touch gates (tasks vs checklist items). **PASS.**
5. **Task recall/bypass/transfer (S12, S15, S16):** action log is append-only by grant + code; every owner change and recall evented exactly once; bypass requires a reason. Residuals: rule/template CRUD audit unpinned (**TM-5, minor**), 404/403 oracle (**TM-4, minor**), stored-XSS rendering check at code review. **PASS with minors.**
6. **Per-role overdue/follow-up derivation (S19):** scoped correctly per role; follow-ups are caller-scoped by construction; m-1529(2)'s owned-vs-assigned reading is a one-predicate product call, not a security delta. **PASS.**
7. **Per-user AppSync channel (S13):** channel naming pinned, **subscription-side auth not** — the exact cross-user leak class as notification-service TM-6, and this change is the one landing the AppSync wiring. **FAIL → TM-1 (m-1653), major; per-user auth pinned as a precondition before build.**
8. **Assignment-change audit (S12, TM-5):** project/task ownership changes are fully audited (append-only history + action log, actor+timestamp, evented). Supervision changes audited via `write_audit_entry` same-txn. Rule/template CRUD "audited" claim unpinned. **PASS with minor TM-5.**

## 6. Verdict

**CHANGES_REQUESTED** — three majors, all owned by `technical-designer` (TM-2 OPTION B would additionally need `solution-architect`):

| Finding | Severity | Board | Owner |
|---|---|---|---|
| TM-1 — pin per-user AppSync subscription auth (Cognito JWT / Lambda authorizer, `sub` == path userId; shared API key publish-side only) | major | m-1653 | technical-designer |
| TM-2 — resolve ownership-vs-`assignedCustomers` divergence for claim/assign/transfer/rule targets (validate target customer coverage, or ADR-level ownership access) | major | m-1654 | technical-designer (+ solution-architect if OPTION B) |
| TM-3 — scope PGM `projectAssignmentRule` maintenance (supervised-coverage customers, supervised-PM targets) | major | m-1655 | technical-designer |
| TM-4 — 404-before-403 existence oracle: document or align | minor | m-1656 | technical-designer |
| TM-5 — pin audit mechanism for rule/template CRUD (`write_audit_entry` or explicit #18 deferral) | minor | m-1657 | technical-designer |

All five must be answered in-thread; TM-1/TM-2/TM-3 fixes re-verified before PASS. The 26 Redocly errors on `project-management.yaml` (#16's `/document*` paths, m-1644) were excluded per handoff; nothing in this change's contracts depends on them.
# Threat Model — add-project-hierarchy-model

- **Change:** `add-project-hierarchy-model`
- **Stage:** threat-model (after detailed design)
- **Reviewer:** security-reviewer
- **Inputs:** `design.md` (HLD security section + detailed design), `proposal.md`,
  spec deltas (`product-ordering`, `service-ordering`, `project-management`),
  `contracts/openapi/{product-ordering,project-management}.yaml`,
  `contracts/asyncapi/{product-ordering,project-management}.yaml`,
  ADR-0034/0035/0036, `docs/architecture/architecture-brief.md`, AGENTS.md.
- **Verdict:** **PASS** (cycle 1 re-run, run `ae30ac3e-36f5-45d1-8f9c-a16b017c4b2a`).
  TM-01 (major) and TM-02 (minor advisory) are verified fixed/addressed in
  `design.md` and `contracts/openapi/product-ordering.yaml` — see the
  verification log below. No unresolved major or blocker finding. All other
  required mitigations remain covered by the design (STRIDE table and
  Galaxy-specific checks).

## Verification log — cycle 1 re-run (2026-12-28)

- **TM-01 verified fixed.** `design.md` › Workflows › child-order intake step 3
  now validates that the parent **belongs to the order's customer** (the
  parent's `relatedParty` `role: customer` ids compared with the child's — a
  local read of the parent order row; mismatch → `400 InvalidReference`), with
  a rationale paragraph citing the agreement-check limitation (a
  multi-customer agreement passes the delivered customer-is-party check for
  both customers). `design.md` › Error model carries the cross-customer parent
  case under `400 InvalidReference`; › Test design hooks adds a dedicated
  cross-tenant parent test on **both** entries (no order created, no roll-up
  event for A, same-key resubmission returns the original rejection) plus a
  same-customer companion. `contracts/openapi/product-ordering.yaml` carries
  the check in the `POST /productOrder` description, the BadRequest
  `InvalidReference` case list, and a `parentOtherCustomer` error example.
  The check is stricter than the spec delta and does not contradict it (the
  spec's "missing or invalid reference … 400 naming it" covers it; no spec
  change needed).
- **TM-02 verified addressed.** `design.md` › Handlers and modules carries an
  "Async command entry (TM-02)" paragraph: every new rolloutGroup/release
  command registers with the delivered generic command envelope
  (`command_consumer.py` — `CommandName` vocabulary + `_COMMAND_HANDLERS`
  registry in `commands.py`, verified present in the delivered code), the
  envelope payload validated by the same closed REST body models, and the
  delivered consumer supplies the trusted-producer principal assertion, the
  same Cedar decision per message, the shared principal-scoped
  `IdempotencyGateway` and the permanent-reject/transient-redelivery
  classification unchanged. › Test design hooks adds a "Dual command entry"
  hook asserting the spec's "over either the synchronous or the asynchronous
  command entry" idempotency per command.
- **No new contradiction introduced by the edits.** Re-read of the intake
  validation chain, error model and test hooks against the spec deltas and
  both contracts: consistent. Checks run in this re-run:
  `npx --yes @redocly/cli lint contracts/openapi/product-ordering.yaml` →
  valid; `npx openspec validate add-project-hierarchy-model --strict` → valid.
- **Board:** m-4036 (TM-01 challenge) verified and closed by the raiser;
  m-4037 (TM-02 advisory) answered in-thread.

---

## Assets and data classification

| Asset | Classification | Where it lives | Notes |
|---|---|---|---|
| ProductOrder payloads (items, places, characteristics, references) | Customer business data — **confidential** | DSQL `product_order` (product-ordering) | CPQ-submitted; validated at intake |
| Order classification + hierarchy references (`orderClassification`, `parentOrderReference`, `projectReference`, `agreementReference`) | Customer business data — confidential; ids only | Typed columns `order_classification`, `parent_order_id`, `project_external_id` (PO migrations 0026–0028) | Server-assigned; never accepted on create payload |
| Umbrella roll-up state | Customer business data — confidential | The umbrella order's own `state` column | Internal-only transitions; not settable via update |
| Rollout groups, releases, site membership, site `release_state` | Customer business data — confidential | New PM tables `project_rollout_group`, `project_release`, `project_release_site` + `project_site` columns (PM migrations 0123–0128) | Own-PM user id is an internal user reference, not PII beyond delivered trail |
| Derived change path / `live` condition | Derived — read time only | Never stored (ADR-0036) | No drift surface |
| M2M client-credentials tokens (product-ordering → project-management read, event publishing) | **Credentials — secret** | Secrets Manager only (delivered per-component identities, ADR-0003) | No new secret introduced by this change |
| Cedar policy decisions (customer scoping) | Authorization state | Verified Permissions (`GalaxyIdentity` store) | Fail-closed; new actions `manageRolloutGroup`, `manageRelease`, `readProjectReleaseView` |
| Events on the EventBridge bus (5 new PM types + parent roll-up events) | Customer business data — ids and state only | EventBridge bus, SQS/DLQ, S3 event archive | No secrets, no PII beyond delivered audit trail |
| Idempotency records | Operational | DynamoDB (delivered Powertools table, TTL) | Key scoped to the authenticated principal (contract) |
| Audit trail (release-state changes, group/release commands) | Operational — confidential | Delivered per-component audit | Correlation id populated |

No new PII class is introduced. No model API keys are touched (no new agent,
model profiles unchanged).

## Trust boundaries and entry points

| # | Boundary / entry point | Direction | AuthN | AuthZ | New in this change |
|---|---|---|---|---|---|
| B1 | **CPQ (external, untrusted)** → product-ordering intake: `POST /productOrder` (sync REST) and async SQS command channel | in | Cognito JWT (M2M client credentials) via API Gateway authorizer | Delivered order-intake authorization; `Idempotency-Key` required | Child-order reference validation, released-site gate, umbrella-revision path check, classification stamping |
| B2 | **PM users (Cognito JWT)** → project-management REST: `rolloutGroup` (GET/POST/PATCH, assignManager/assignSite/removeSite), `release` (GET/POST, addSite/removeSite/release), extended `projectSite` reads | in | Cognito JWT authorizer (delivered) | Cedar `manageRolloutGroup` / `manageRelease` / `readProjectData` / `manageProjectData`, customer-scoped, **fail-closed 503** | All new commands; new Cedar actions |
| B3 | **project-management async command channel** (delivered `command_consumer.py`: SQS + DLQ, trusted-producer principal assertion) | in | Queue `sqs:SendMessage` restricted to trusted internal principals (delivered CDK) | Same Cedar decision as REST on every message; principal-scoped `IdempotencyGateway` (delivered, generic) | New commands must register here (see TM-02) |
| B4 | **product-ordering → project-management M2M read**: `GET /customerProject/{id}/releaseView` (new edge) | internal | Component's own M2M token from Secrets Manager | Cedar `readProjectReleaseView` bound to `sourceComponent == "product-ordering"`; fail closed; **not** a PM-scoped read | New `ProjectClient`; base URL fixed in stack config |
| B5 | **Event bus consumers**: project-management order feed (`ProductOrderCreateEvent`/`StateChangeEvent`), service-ordering decomposition consumer, hub listeners | internal | Hub publish endpoint M2M-token protected (delivered) | Consumers dedupe on `eventId`; SQS redrive maxReceiveCount 5 + DLQ | 5 new PM event types; parent roll-up events on the existing type |
| B6 | **Agents / MCP tools**: project-status agent (new `rolloutGroup`/`release` tools), order-intake agent (new rejection reasons) | in | AgentCore Gateway; delivered permission model | `identity-access` permission model for side-effecting tools | New tools mirroring operationIds; no new agent |
| B7 | **UIs**: Project Portal hierarchy panel, Studio umbrella cockpit | in | Cognito (PKCE), tokens in memory only | Delivered assigned-customer scoping; hierarchy reads inherit `readProjectData` | New views; AppSync Events live updates |
| B8 | **Backfill migration** (PM 0128) and CPQ simulator templates | internal / demo | Migration runner (delivered) | — | Backfill `released`, no events, no audit; simulator umbrella/child templates |

Outbound calls: only B4 (fixed base URL, no user-influenced URL). No new
webhooks, callbacks or polling. No new external system or registry entry.

## STRIDE table

| ID | Threat (S/T/R/I/D/E) | Affected element | Likelihood / Impact | Required mitigation | Design covers it? |
|---|---|---|---|---|---|
| S1 | Spoofed or forged hierarchy references (fake parent/agreement/project ids) at child-order intake | B1 → product-ordering intake | Med / High — a wrongly accepted child order pollutes roll-ups, milestones and site views | Validate every reference at intake on both entries: parent exists, is umbrella, not child/revision, **belongs to the order's customer**, roll-up not final; agreement is the parent's and names the order's customer as a party; project exists, belongs to the order's customer, `active`; every place a released site of that project | **Yes** — design › Workflows › child-order intake steps 3–4; ADR-0035; contract `InvalidReference` cases. The parent-customer gap (former TM-01) is verified fixed in the cycle 1 re-run |
| S2 | Forged or stolen M2M token calling `releaseView` or PM commands | B2, B4 | Low / Med — cross-component data read or command execution | Cognito client-credentials tokens from Secrets Manager; Cedar `readProjectReleaseView` bound to `sourceComponent == "product-ordering"`; fail closed | **Yes** — design › Security and IAM; contract `releaseView` description |
| S3 | Forged events injected on the bus (fake roll-up or release events) | B5 | Low / High — projection corruption | Hub publish endpoint protected by the component's dedicated M2M token (delivered); consumers dedupe on `eventId` | **Yes** — delivered asyncapi security (`cognitoBearer` on every publish operation); design › Events |
| T1 | Mass assignment: `orderClassification`, `state`, `releaseState`, `changePath`, `rolloutGroupId`, `releaseId` set by a caller | B1, B2 | Med / Med — state-machine or lifecycle bypass | Closed create/update payloads (`additionalProperties: false`); classification server-assigned and rejected on create/patch; roll-up state not settable via update (400); `changePath`/`releaseId` derived, read-only; `releaseState` only via the release command | **Yes** — verified in both contracts (`ProductOrderCreate`/`ProductOrderUpdate` closed allowlists; `RolloutGroupPatch` closed against `{name}`; spec scenario "Umbrella state cannot be set through an update") |
| T2 | Roll-up state tampering via a command-driven transition to an internal-only target (`acknowledged → failed`, `inProgress → cancelled`) | B1 fulfillmentStatusReport/cancel paths | Low / Med — forged parent state | The two exceptions are internal-only (`ALLOWED_ROLLUP_TRANSITIONS` used only by the roll-up applier); command-driven transitions to those targets reject 409 `StateConflict` | **Yes** — ADR-0034 decision 2; design › Workflows › roll-up step 4; contract state-machine documentation; Schemathesis must keep command paths 409 (design › Test hooks) |
| T3 | Release-state tampering or partial (non-atomic) release | B2 `POST /release/{id}/release` | Low / Med — sites released without the batch, or membership mutated after release | One DSQL transaction flips release + all sites; `CHECK` enums; `UNIQUE (site_id)`; 409 guards (`ReleaseAlreadyReleased`, `SiteAlreadyReleased`); membership final once released; released site not removable from group (409) | **Yes** — ADR-0036 decision 4; design › Workflows › release command; DDL in design › Data model |
| T4 | Backfill migration fabricating state changes (events/audit) or running non-idempotently | B8 | Low / Med — false audit trail, duplicate effects | Migration-only (`UPDATE … WHERE release_state IS NULL` re-runnable guard); no outbox rows, no audit entries; migration test asserts both | **Yes** — ADR-0036 decision 2; design › Data model + Test design hooks; spec scenarios |
| R1 | Repudiation of group/release/site-state changes | B2 commands | Low / Med — untraceable changes | Delivered per-component audit trail (one entry per site state change with old/new state + correlation id); events carry populated `correlationid` | **Yes** — design › Workflows › release step 4; spec scenario "A site's release state change is audited" |
| R2 | Repudiation of the backfill itself | B8 | Low / Low | Intentionally no audit entry (spec requirement: data migration, not state change) | **Yes** — spec-mandated; recorded in design and ADR-0036 |
| I1 | IDOR / tenant isolation: a PM reads or mutates another customer's projects, groups, releases or sites | B2, B3, B7 | Med / High — cross-customer disclosure or mutation | Cedar customer-scoped policies on every new command and read; a PM sees only assigned customers; group own-PM must be an active PM assigned to the project's customer (400 otherwise); fail-closed 503 on policy outage | **Yes** — design › Security and IAM; spec scenarios ("An unassigned customer is refused", "Assigning a manager not assigned to the customer is rejected"). The former residual (TM-01, cross-tenant parent reference at intake) is verified fixed |
| I2 | Secrets (M2M tokens) leaking into logs, events, step results or the repo | all | Low / High | No new secret; tokens only in Secrets Manager; events carry ids/state only; no durable functions added (no step results); delivered Powertools structured logging | **Yes** — design › Security and IAM; AGENTS.md §8.5/§8.6 |
| I3 | `releaseView` (all sites' release state + `customerExternalId`) read by a user token or another component | B4 | Low / Med — hierarchy data disclosure | M2M-only endpoint; Cedar action bound to product-ordering's `sourceComponent`; not part of the PM REST surface; fail closed | **Yes** — contract `getProjectReleaseView` description; design › Security and IAM |
| D1 | Denial of child-order intake via project-management outage or slow reads | B1 ← B4 | Med / Med — intake unavailability (accepted coupling) | Fail-closed 503 `ProjectManagementUnavailable`, nothing stored, idempotency record not consumed as success; bounded one round trip (connect 2 s / read 3 s, no retries in path); SQS redelivery + DLQ on the async entry; transactional/umbrella acceptance unaffected | **Yes** — ADR-0035; design › NFRs › Availability; spec scenario "Reference lookup unavailable fails intake cleanly" |
| D2 | Hot-umbrella OCC contention (many children completing at once) | product-ordering roll-up | Med / Low — latency, retry exhaustion | Jittered-backoff OCC retry (≤ 5 attempts) inside the existing transaction wrapper; showcase volumes bound it (≤ 20 children/umbrella) | **Yes** — design › Risks; ADR-0034 |
| D3 | Oversized `releaseView` or release batches | B4, B2 | Low / Low | Bounded read model; ≤ 50 sites/project, ≤ 200 sites/release (showcase volumes) | **Yes** — design › NFRs › Volumes |
| E1 | Privilege escalation: assigning an arbitrary user as a group's own PM | B2 `assignManager` | Low / Med — unauthorized governance role | Own-PM must be an active project manager assigned to the project's customer (400 otherwise); ownership does not widen customer scoping | **Yes** — design › Security and IAM; spec scenarios |
| E2 | Agent tool overreach: side-effecting MCP tools (`createRolloutGroup`, `releaseRelease`, …) executed without authorization | B6 | Low / Med — unauthorized mutations | Agents act only through AgentCore Gateway tools under the delivered `identity-access` permission model; no new agent; no side-effecting tool outside it; eval cases for new rejection reasons | **Yes (design level)** — design › MCP and agents; verify tool allowlists and confirmation behavior at code review |
| E3 | Roll-up manipulation via revisions (a revision counted as a child, or a revision/child used as a parent) | B1 intake | Low / Med — forged parent state | `childRevision` excluded from every roll-up; revisions classified by the supplemented order; a child order or revision cannot be a parent (400); a revision naming a different parent/agreement/project is rejected (400) | **Yes** — design › Workflows › classification step 2; contract `InvalidReference` cases; spec scenarios |
| E4 | Cross-tenant reference: a child order of customer B referencing customer A's umbrella | B1 | Low / High — A's roll-up state and milestone derivation mutated; B's items surfaced in A's milestone jeopardy reasons | Parent order must belong to the order's customer (or an explicit, stated guarantee that the delivered agreement model makes this impossible) | **Yes — verified fixed (cycle 1):** intake step 3 validates the parent's `role: customer` party ids against the child's (local read; `400 InvalidReference`); contract `InvalidReference` case list + `parentOtherCustomer` example |

## Galaxy-specific checks

1. **SSRF via registry URLs / outbound calls.** No new external system,
   registry entry or user-influenced URL. The only new outbound call is the
   `ProjectClient` to project-management, whose base URL comes from fixed stack
   configuration (`PROJECT_MANAGEMENT_BASE_URL`), **never request- or
   event-derived** (design › Integration; ADR-0035 decision 1). The delivered
   integration-hub SSRF guard is not in the path. **Covered.**
2. **Callback spoofing and replay.** This change adds **no** callback endpoints,
   no `wait_for_callback` and no polling (design › Security: "Callback
   authentication: N/A"; design › Workflows: no new durable functions). The
   delivered callback machinery is untouched. **Covered (N/A).**
3. **IDOR / PM scoping.** Every new PM command and read is customer-scoped via
   Cedar (`manageRolloutGroup`, `manageRelease`, delivered `readProjectData`/
   `manageProjectData`), fail-closed 503 on policy outage; a PM sees only
   assigned customers; own-PM assignment validated against active PMs assigned
   to the customer; `releaseView` is M2M-only and bound to
   `sourceComponent == "product-ordering"`; child-order intake validates the
   parent umbrella's customer against the child's (TM-01, verified fixed in
   the cycle 1 re-run). **Covered.**
4. **Prompt injection through tool outputs/documents and agent tool
   overreach.** CPQ-supplied strings (site names/codes, group names, product
   characteristics) flow into events, UIs and agent tool outputs. The delivered
   baseline treats tool output and documents as untrusted input; this change
   adds no new agent and routes all new tools through AgentCore Gateway under
   the delivered permission model, with 3–5 eval cases per touched agent
   (design › MCP and agents; Test design hooks). **Covered at design level**;
   code review must verify no unsafe HTML injection of these strings in the
   Portal/Studio views and that side-effecting tools keep confirmation/
   permission gating.
5. **Secrets in durable step results, logs or events.** No durable functions are
   added (no step results exist for this change); no new secret is introduced
   (the product-ordering M2M token is reused from Secrets Manager); events and
   audit carry ids, states and correlation ids only. **Covered.**
6. **Mass assignment in TMF PATCH.** `ProductOrderUpdate` is a closed allowlist
   and the roll-up `state` is not settable (400 naming the field);
   `RolloutGroupPatch` is closed against `{name}`; `releaseState`,
   `changePath`, `rolloutGroupId` and `releaseId` are read-only/derived on
   `projectSite`. Verified against both contracts. **Covered.**
7. **DLQ replay safety (idempotency).** Commands require `Idempotency-Key`
   (gateway-hashed, **scoped to the authenticated principal** — a duplicate
   under another principal's key cannot replay the first caller's result);
   consumers dedupe on `data.eventId`; the order feed is idempotent under
   redelivery; a redelivered child change publishes nothing (the transition is
   already applied, so the mapped roll-up equals the current state); rejected
   commands publish nothing; the delivered async command consumer acks
   permanent rejections and redelivers only transient failures to the DLQ
   (maxReceiveCount 5). **Covered.** The former documentation gap (TM-02) is
   verified addressed: the design now states that every new
   rolloutGroup/release command registers with the delivered command envelope
   (`CommandName` vocabulary + `_COMMAND_HANDLERS`), with a dual-command-entry
   test hook asserting the spec's "over either the synchronous or the
   asynchronous command entry" idempotency per command.

## Findings

### TM-01 — Child-order intake does not validate the parent order's customer (major)

- **Element:** product-ordering child-order reference validation (design ›
  Workflows › child-order intake step 3; `contracts/openapi/product-ordering.yaml`
  `InvalidReference` case list).
- **Issue:** The validation chain checks that the parent exists, is an umbrella,
  is not a child/revision, its roll-up is not final; that the agreement is the
  parent's and names the order's customer as a party; and that the project
  exists, belongs to the order's customer and is `active`. It never checks that
  the **parent umbrella order belongs to the order's customer**. If a TMF651
  agreement can name more than one customer as a party (TMF632 `relatedParty`
  is a list), a child order submitted for customer B — carrying the parent's
  agreement, B's own active project and B's released sites — passes every
  existing check while attaching to customer A's umbrella. Consequences:
  B's child orders mutate A's umbrella roll-up state (including the two
  internal-only exception transitions) and A's umbrella milestone derivation
  ("an umbrella order's milestone tracks its child orders' items"), surfacing
  B's item jeopardy reasons to A's project managers — a cross-tenant integrity
  and disclosure issue.
- **Required mitigation:** Add "the parent order belongs to the order's
  customer" to the child-reference validation (a `400 InvalidReference` case),
  or state explicitly in the design that the delivered agreement model
  guarantees single-customer agreements and that this guarantee is the basis
  for the check. Either way the guarantee must be explicit, tested (roll-up
  matrix / intake validation tests) and carried in the contract's
  `InvalidReference` case list.
- **Owner:** `technical-designer` (design.md + `contracts/openapi/product-ordering.yaml`).
- **Severity:** major.
- **Status:** **VERIFIED FIXED (cycle 1 re-run).** design.md intake step 3 now
  validates the parent's `role: customer` party ids against the child's (local
  read; `400 InvalidReference`), with the agreement-check limitation stated;
  the error model and a dedicated cross-tenant test on both entries cover it;
  `contracts/openapi/product-ordering.yaml` carries the check in the POST
  description, the `InvalidReference` case list and a `parentOtherCustomer`
  example. Board thread m-4036 verified and closed.

### TM-02 — Async command entry for the new PM commands is not stated (minor, advisory)

- **Element:** design › Handlers and modules (project-management table).
- **Issue:** The spec scenario "Duplicate group creation is idempotent … over
  either the synchronous or the asynchronous command entry" requires the new
  `rolloutGroup`/`release` commands on the delivered async command channel
  (`command_consumer.py`). The design's handler table lists only REST triggers.
  The delivered consumer is generic (same handlers, principal-scoped
  `IdempotencyGateway`, same Cedar decision per message), so replay safety is
  structurally covered — but the design should state that the new commands
  register with the delivered command envelope so implementation and tests
  cover both entries.
- **Owner:** `technical-designer` (design.md).
- **Severity:** minor — advisory; does not block.
- **Status:** **ADDRESSED (cycle 1 re-run).** design.md › Handlers and modules
  states that every new rolloutGroup/release command registers with the
  delivered command envelope (`CommandName` vocabulary + `_COMMAND_HANDLERS`,
  verified present in `services/project-management/src/project_management/commands.py`),
  with the same closed body models, the same Cedar decision per message and the
  shared principal-scoped `IdempotencyGateway`; a dual-command-entry test hook
  covers both entries. Board thread m-4037 answered in-thread.

## Mitigations verified against the design (summary)

| Required mitigation | Verified in design? |
|---|---|
| AuthN on every entry point (incl. new commands, `releaseView`, async channels) | Yes — Cognito JWT authorizer (delivered), M2M tokens, queue send-permission restriction |
| Customer-scoped AuthZ, fail-closed, new Cedar actions | Yes — design › Security and IAM; contract descriptions |
| Input validation at every boundary; closed payloads | Yes — verified in both OpenAPI contracts |
| Parameterized SQL, DSQL rules (typed columns, CHECK enums, ASYNC indexes) | Yes — design › Data model |
| No `eval`/`exec`, no template/expression evaluation of untrusted input | Yes — no new evaluation surface; JSONata untouched by this change |
| SSRF guard on the new outbound call | Yes — fixed stack-configured base URL |
| Secrets only in Secrets Manager; none in code/logs/events | Yes — no new secret |
| Idempotency + DLQ replay safety | Yes — principal-scoped keys, eventId dedupe, layered retry ownership |
| Internal-only state-machine exceptions not command-reachable | Yes — ADR-0034; contract + Schemathesis hook |
| Parent-order customer consistency at child intake | Yes — verified fixed (TM-01): intake step 3 parent-customer check, error model, cross-tenant test, contract `InvalidReference` case + `parentOtherCustomer` example |
| Async command entry coverage for new PM commands | Yes — verified addressed (TM-02): command-envelope registration stated in design › Handlers and modules + dual-entry test hook |

## Code-review carry-forwards (for the implementation review)

1. Verify command-driven transitions to `acknowledged → failed` and
   `inProgress → cancelled` still return 409 (contract + Schemathesis).
2. Verify `orderClassification` is rejected on create/patch payloads.
3. Verify no tokens in `localStorage`, no `dangerouslySetInnerHTML` of
   CPQ-supplied strings (site/group names) in the new Portal/Studio views.
4. Verify new MCP tools stay inside the delivered permission model and that
   side-effecting tools keep confirmation gating.
5. Verify the backfill migration test asserts no outbox rows and no audit
   entries, and is re-runnable.
6. Verify `releaseView` is denied for user tokens (Cedar `sourceComponent`
   binding) in integration tests.
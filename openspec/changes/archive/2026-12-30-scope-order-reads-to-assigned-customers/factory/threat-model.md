# Threat model: scope-order-reads-to-assigned-customers (pre-build, STRIDE)

Mode: `threat-model` (after detailed design). Inputs read: `design.md` (HLD
Security, Decisions D1–D8, Detailed design — Contracts, Data model, Handlers,
Security and IAM, Configuration, Error model, Test design hooks), `proposal.md`,
the three spec deltas (`specs/product-ordering/spec.md`,
`specs/service-ordering/spec.md`, `specs/identity-access/spec.md`), ADR-0049
(order-customer projection and shared read), ADR-0050 (dedicated Cedar actions
and permits), `contracts/openapi/product-ordering.yaml` (1.5.0 diff),
`contracts/openapi/service-ordering.yaml` (1.1.0 diff),
`infra/lib/identity-stack.ts` (policy store, `cedarPolicies`,
`buildCedarSchema()`), `infra/lib/product-ordering-stack.ts`,
`infra/lib/service-ordering-stack.ts`, `packages/py-common/src/galaxy_common/policy.py`,
`packages/py-common/src/galaxy_common/directory.py`,
`packages/py-common/src/galaxy_common/tmf.py`, `packages/py-common/src/galaxy_common/db.py`,
`services/product-ordering/src/product_ordering/validation.py` (`customer_party_ids`,
revision guard), `services/product-ordering/src/product_ordering/accept.py`,
`services/service-ordering/src/service_ordering/domain.py`,
`services/identity-access/src/identity_access/assignments.py`, AGENTS.md §7/§8.6.

Baseline verified in this checkout before writing: product-ordering and
service-ordering read handlers are authentication-only today (no Cedar call);
`GET /auditRecord` is the one Cedar-guarded read (`viewProductOrderData` on
`ProductOrderAudit`, `orderOperations`/`integrationEngineer`); the policy store
is `validationSettings.mode: OFF` with `adminFullAccess`, `productOrderAuditReadAccess`
and the delivered role permits; both ordering stacks already set
`GALAXY_VP_POLICY_STORE_ID`, grant `verifiedpermissions:IsAuthorized` on
`policyStoreArn`, hold `dsql:DbConnect`/`DbConnectAdmin` on the shared cluster,
and carry the unchanged `GALAXY_AUTH_AUDIENCE` lists
(`product-ordering-stack.ts:480,493,539-549`;
`service-ordering-stack.ts:331,337,360,368`); the contract diff adds `403`/`503`
to the eight read operations only and leaves `GET /auditRecord` untouched; the
backfill JSON extraction (design §Data model 1) matches
`validation.customer_party_ids` (validation.py:457-477) case by case; no open
board thread is addressed to this run.

**Verdict: PASS** with three minor advisory findings (one fail-closed LLD
correctness edge, two wording/enforcement clarifications — §6). No blocker or
major; no missing security mitigation. The residuals in §7 are accepted and
the build-verification points in §8 are carried into the security code review
(`factory/review-security.md`).

This threat model and the later implementation review are separate artifacts:
this file covers design/contracts; `review-security.md` will verify the
delivered code against §8.

---

## 1. Assets and data classification

| Asset | Classification | Where | Notes |
|---|---|---|---|
| Product order payloads (`order_payload`: externalId, place, `relatedParty`, billingAccount, items, commitments) | Business-confidential (enterprise customer identifiers/names, order content; **not** natural-person PII, no payment data) | DSQL `product_order`, served by `GET /productOrder*` | The read-scoping target; the leak this change closes (OM-SEC-02). `relatedParty` role `customer` ids define scope |
| Service order payloads and items (`order_payload` decomposition snapshot, typed `product_order_id`) | Business-confidential | DSQL `service_order`, served by `GET /serviceOrder*` | Scope is derived from the originating product order's current customer refs, not the snapshot |
| Order customer attribution (`product_order_customer`: `product_order_id`, `customer_key`, `inherited`) | Business-confidential (business identifiers, not secrets, not PII) | New DSQL projection table; index `product_order_customer_customer_idx` | Owned/written by `product-ordering`; read-only joined by `service-ordering` (ADR-0049) |
| Order audit history (`product_order` audit entries) | Business-confidential | DSQL audit tables, `GET /auditRecord` | Authorization unchanged: `viewProductOrderData` on `ProductOrderAudit`; PM refused |
| Identity directory (`identity_customer_assignment`, `identity_program_assignment`, `identity_audit_entry`, users/roles) | Internal / access-control data | Shared DSQL cluster | Read at decision time by `galaxy_common.directory` / `policy.authorize`; unchanged |
| Cedar policy store (schema, 18 policies) | Security configuration | `Galaxy-dev-Identity` / Verified Permissions | 5 additive permits; validation OFF (reference schema) — delivered posture |
| Cognito JWT (user) and client-credentials tokens, M2M client secrets, `GALAXY_VP_POLICY_STORE_ID` | Secrets / credentials | Cognito, Secrets Manager, stack env | No new secret, env var, KMS key or IAM role; M2M secrets read at runtime; never in code/logs/errors/step results |
| Refusal audit entries (`identity_audit_entry`) | Audit (access-control) | Shared DSQL | Deny/503 outcomes with actor, target resource type[:id], correlation id; success reads write nothing |
| Error bodies / response headers | Public response surface | API Gateway HTTP API | TMF `Error` only (`TmfError` has no exception-text field, tmf.py:99-112); no order data, no counts on refusal |

No model API keys, model profiles, agent tool registries or durable step
results are involved: this change adds no agent, MCP tool, durable workflow,
queue, event, callback, connector or simulator.

## 2. Trust boundaries and entry points

| Boundary / entry point | AuthN | AuthZ (this change) | Notes |
|---|---|---|---|
| **B1 — caller → API Gateway HTTP API → handler (product-ordering)** | Cognito RS256/JWKS handler-side (`tmf_handler auth=AuthConfig`), audience = PKCE web client + CPQ simulator + service-ordering + project-management + orchestration + notifications M2M clients (unchanged, `product-ordering-stack.ts:493`) | `readProductOrderData` on `ProductOrderCollection` (gate) + `ProductOrder` (item) — NEW, fail closed (403 deny / 503 outage); `manageProductOrder`, `setProductOrderCommitmentDate`, `viewProductOrderData` unchanged | 8 reads: `GET /productOrder`, `/productOrder/{id}`, `/productOrder/{id}/productOrderItemRelationship`, `/cancelProductOrder/{id}`; audit `GET /auditRecord` unchanged |
| **B1 — caller → API Gateway → handler (service-ordering)** | Same (audience = web + own M2M + orchestration, unchanged, `service-ordering-stack.ts:337`) | `readServiceOrderData` on `ServiceOrderCollection` (gate) + `ServiceOrder` / `ServiceOrderDecomposition` (item) — NEW, fail closed; `manageServiceOrder` unchanged | 4 reads: `GET /serviceOrder`, `/serviceOrder/{id}`, `/cancelServiceOrder/{id}`, `/decomposition/{productOrderId}` |
| **B2 — handler → Verified Permissions** | IAM `verifiedpermissions:IsAuthorized` on `policyStoreArn` (existing) | One `IsAuthorized` per collection read, two per single/sub-resource read (gate then item with `resource_id` + `targetCustomers`); 3 s timeout, no retry; fail closed | `authorize()` (policy.py) extended with `target_customers`; deny → denied audit + 403; outage → failed audit + 503; audit-write failure → contained 500 still denied (TM-05) |
| **B3 — handler → shared Aurora DSQL** | IAM `DbConnect`/`DbConnectAdmin` on shared Foundation cluster (existing, no VPC) | Parameterized SQL only; gate decision before any order load; collection SQL row filter on `product_order_customer`; item effective keys from projection; service-ordering read-only join on its typed `product_order_id` | New table/index + backfill migrations 0037–0040 (product-ordering only); service-ordering never writes the projection and never reads `product_order`/`order_payload` |
| **B3b — service-ordering → `product_order_customer` (cross-component read seam)** | Same shared-cluster role | Read-only join by code ownership (no IAM table-level write isolation — accepted, ADR-0049) | Narrow columns only (order id, customer key, inherited flag); schema change = shared-contract change |
| **B4 — policy-store authoring (deploy-time)** | Deploy credentials | Cedar schema actions/resource types + five permits in `identity-stack.ts`; validation OFF; stack tests assert exact statements + counts; real-Cedar dev smoke | No policy added to component stacks or `identity-access-stack.ts` |
| **B5 — async order intake (SQS consumer, product-ordering)** | Queue policy / IAM only (existing) | No Cedar step (unchanged); same `_accept_core` as sync accept | Only change: `product_order_customer` rows written in the same transaction as the order row; no new queue/DLQ |
| **B6 — UIs (Project Portal, Galaxy Studio)** | Cognito PKCE + existing UI auth | No UI change; Portal `HierarchyPanel` keeps `GET /productOrder/{id}` under the documented precondition (order carries the project's customer); Studio operations/admin unchanged | Accepted limitation: `relatedParty` PATCH on a project-linked order gives the old PM 403 from the Portal read |
| **B7 — machine consumers (service-ordering, project-management, notifications, orchestration)** | Client-credentials tokens (existing audiences) | `orderReadClient` (`principal is Client`) — full read access, including no-customer orders | Matches pre-change auth-only read posture (audience clients already could read); spec requires machine callers keep full access |

**No new entry point of the higher-risk kinds:** no webhook/callback receiver
(N/A — callback spoofing), no outbound HTTP call/connector/simulator/registry
URL (N/A — SSRF), no new background job/scheduler/durable function, no new
event, no agent/MCP tool, no new UI route or form. Existing non-order reads in
product-ordering (`GET /intakeRoutingRule*`, `GET /contractedValueValidationRule*`)
remain authentication-only as delivered; they are rules configuration, not
order data, and are out of this change's scope (§7.12).

## 3. STRIDE table

L/I: L = low, M = medium, H = high (showcase/dev; no real customer data yet).
"Design covers" = the design already specifies the mitigation (with location).
T-6 is covered for the security direction and partial for the grant direction
(advisory finding TM-01, §6).

| # | Threat (STRIDE) | Affected element | L/I | Required mitigation | Design covers (where) |
|---|---|---|---|---|---|
| T-1 | **S** — IDOR: a customer-scoped PM reads another customer's order (or a no-customer order) by id | `GET /productOrder/{id}`, `GET /serviceOrder/{id}` | M/H | Gate decision on collection resource before load; load; item decision on record resource with `targetCustomers` = order's effective customer keys; Cedar permit `assignedCustomers.containsAny(targetCustomers)`; 403 on deny with no data; empty target set (no customer) denies | **Yes** — D2/D4; Detailed Handlers steps 2–4 + per-endpoint rows 2, 6; Cedar permits `orderReadScopedProductOrderRecord` / `orderReadScopedServiceOrderRecord`; spec scenarios `A project manager cannot read another customer's order by id`, `... with no customer reference`, `... unassigned customer's order is forbidden` |
| T-2 | **I** — Disclosure through collection totals, paging or the `state` filter (count of hidden orders / out-of-scope rows) | `GET /productOrder`, `GET /serviceOrder` | M/M | Count and page built from one SQL condition list + same bound params (`state`, `EXISTS product_order_customer(customer_key = ANY(%s))`); scoped `X-Total-Count`/`X-Result-Count`; `state` combined before count; empty scope → 200/0/0 without query; no Python post-filter; `fields=` never reaches SQL | **Yes** — D1/D4 step 3; Data model §3 (`_LIST_SCOPED_CONDITION` product and service, `count_from`/`select_from` shared predicate); spec scenarios `Paging totals count only visible orders`, `The state filter counts only visible orders` |
| T-3 | **I** — Sub-resource bypass: relationships, cancellations or decomposition status read without the parent order's scope | `GET /productOrder/{id}/productOrderItemRelationship`, `GET /cancelProductOrder/{id}`, `GET /cancelServiceOrder/{id}`, `GET /decomposition/{productOrderId}` | M/H | Same collection gate before load; load + effective-key lookup in one transaction; item decision on the parent record (`ProductOrder` = parent order id; `ServiceOrder` = service order id; `ServiceOrderDecomposition` = product order id) with `targetCustomers`; 403 returns no data and no count; unknown → 404 | **Yes** — D4 step 4; Detailed Handlers per-endpoint rows 3, 4, 7, 8; schema `ServiceOrderDecomposition`; permit `orderReadScopedServiceOrderRecord` covers `ServiceOrder \|\| ServiceOrderDecomposition`; spec scenarios `Item-relationship reads of an out-of-scope order are forbidden`, `Cancellation reads follow the order's customer`, `Decomposition status reads follow the product order's customer`, cancellation/decomposition out-of-scope scenarios |
| T-4 | **I** — `serviceOrder?productOrderId=` used as an existence oracle for a product order (unknown vs out-of-scope) | `GET /serviceOrder` collection filter | L/L | For a scoped caller resolve the named product order's effective keys from the projection; keys empty (unknown/no customer) or no intersection with the scope → identical 403 TMF `Error`, no orders, no count, denial audited (target `ServiceOrderCollection`); intersecting → proceeds with filter **plus** the scoped predicate; unrestricted callers keep unchanged empty-200 behaviour | **Yes** — D4 step 5; Detailed Handlers row 5; contract `ProductOrderFilter` description; spec scenario `A project manager filtering by another customer's product order is refused` (both unknown and out-of-scope 403) |
| T-5 | **I** — No-customer orders shown to a scoped caller | Collections, single read, sub-resources, service orders of a no-customer product order | M/M | No projection rows for an order with no customer reference → absent from scoped collections/counts; item decision context carries the empty `targetCustomers` set → `containsAny` false → implicit deny 403; hidden from scoped callers, visible to unrestricted callers | **Yes** — D1 ("No rows for an order with no customer reference"), D4 steps 3–4, D8; Data model §§1–2 (`0039` yields nothing for no-customer; `0037` no rows); spec scenarios `A project manager cannot read an order with no customer reference`, `A revision of an order with no customer stays hidden`, `An order with no customer is not readable by a project manager` |
| T-6 | **I** — Revision attribution error: a revision inherits the wrong customer (leak) or loses its rightful customer's access | `product_order_customer` inherited rows; accept; `PATCH relatedParty`; backfill `0040` | L/M | Accept copies own keys or the supplemented order's current rows (`inherited=true`); PATCH replaces own rows / reverts a revision to the supplemented order's current rows / recopies inheriting revisions of the patched order in the same transaction; backfill `0040` copies the nearest ancestor's own keys (non-recursive ≤4 hops); item decision reads the projection (effective set), never the payload | **Yes for disclosure (fail closed); partial for grant** — D1, Data model §§1–2, lines 808–829; ADR-0049 Decision 2. Zero-row revisions of a previously no-customer order are not recopied after the parent gains a customer, and the PATCH walk is capped at 4 hops (advisory TM-01, §6). Missing rows never widen access (§D8) |
| T-7 | **S** — Role-precedence defect: a mixed-role user wrongly scoped or wrongly unrestricted; the handler and the Cedar permit disagree | Cedar permits; `is_customer_scoped` / `customer_scope_for_reads` | L/M | One definition shared: scoped = holds `customerProjectManager` or `programManager` AND none of `admin`, `orderOperations`, `integrationEngineer`, `internalReadOnly`; Cedar `orderReadUnrestricted` (four roles OR neither scoped role), scoped permits negate all four; py-common predicate implements the identical rule for the SQL filter; role claims come from verified JWT `cognito:groups` | **Yes** — D2, D3; Detailed Handlers py-common section (lines 960-983); Security and IAM ("Role semantics"); permits `orderReadUnrestricted`, `orderReadScopedCollections`, `orderReadScoped*Record`; stack tests assert the statements; spec scenario `A caller holding a scoped role and an unrestricted role is not scoped` |
| T-8 | **S/I** — Stale access after unassignment or role change | Decision-time directory read (`customer_scope`); JWT roles | L/M | Assignments/supervision read per decision (no cache) → unassignment takes effect on the next request; roles come from the verified token → a role change requires a fresh token (delivered behaviour); the gate and item decisions both read the directory and fail closed | **Yes** — D4, D8, Integration ("Identity resolution"), Security and IAM; `directory.customer_scope` (directory.py:147-170); identity spec scenarios `Assignment change takes effect on the next order read`, `Role change takes effect on the next order read`, product-ordering `Unassignment removes order access on the next request` |
| T-9 | **I/D** — Policy-service or identity-directory outage fails open or returns partial data | Every read (gate + item decisions) | L/H | Gate decision before any load (outage → 503 before load); item decision after load (outage → 503, loaded rows discarded, never serialized/logged); 3 s timeout, no retry; deny/503 audited (`request.denied`/`request.unavailable`); audit-write failure → contained 500, request stays denied (TM-05); directory failure inside `authorize`/`customer_scope` fails closed (503 path); no 200 with partial data | **Yes** — D4 steps 2, 4; D8; Error model; Failure recovery rows 1–3; policy.py fail-closed path (lines 337-407); `map_exception` maps OperationalError/OccExhaustedError to 503 (tmf.py:160-190). Response-mapping precision for the handler-side directory failure: advisory TM-02 (§6) |
| T-10 | **T** — Projection tampering / cross-component write boundary: a writer other than `product-ordering` mutates `product_order_customer` to widen scope; service-ordering reads more than the narrow projection | `product_order_customer`; shared DSQL cluster; `DbConnectAdmin` | M/H | Table owned/written only by `product-ordering` (accept, PATCH, migrations); `service-ordering` read-only join on `service_order.product_order_id`, never writes and never reads `product_order`/`order_payload`; schema change = shared-contract change (ADR-0049); all writes inside the order transaction (OCC-serialized) | **Partial — accepted residual** — ADR-0049, D1, Data model §4; IAM grants `DbConnectAdmin` to both components (no table-level write isolation in DSQL); enforced by code ownership, review and tests (§7.4). No read model bypass found in the design |
| T-11 | **T/I** — Missing or partial projection row (legacy/backfill gap) widens access or corrupts counts | Projection reads; backfill | L/L | Missing row = order treated as having no customer → hidden from scoped callers (403 single, absent from collections), visible to unrestricted; never widens; `0039`/`0040` idempotent (`ON CONFLICT DO NOTHING`, guarded inserts); re-run is a no-op | **Yes** — D8 ("A missing projection row ... fails closed"), Risks ("Backfill correctness"), Data model §1; Failure recovery row 5 |
| T-12 | **T** — Backfill SQL error: wrong JSON extraction, duplicate rows, malformed payload crash, row-limit failure | Migrations `0039`, `0040` | L/M | Extraction mirrors `validation.customer_party_ids` case by case (object `partyOrPartyRole` id only, else entry id; string and non-empty; non-array `relatedParty` → none); `jsonb_typeof` guards (`'[]'` fallback, `entry` object check); `SELECT DISTINCT`; `ON CONFLICT DO NOTHING`; one statement per file; migration tests/parity/bundle counts; 3,000-row DSQL transaction limit noted with id-range chunking procedure; depth >4 stays un-projected (fail closed) | **Yes** — Data model §1 (SQL + parity counts 42/25/18 + tests); verified the SQL matches `validation.customer_party_ids` (validation.py:457-477) and the guards handle non-object/non-string/empty values; accepted bounds in §7.8 |
| T-13 | **E/T** — Policy-store authoring defect: validation OFF lets a malformed permit/schema ship, or the deployed VP engine lacks `containsAny`, wrongly allowing or denying reads | `cedarPolicies`, `buildCedarSchema()`, item decision | L/H | Five additive permits authored from one rule; `principal is User` guard on every User permit (ICA-08), `principal is Client` only on `orderReadClient`; schema gains the two actions + three entity types; `identity-stack.test.ts` asserts exact statement texts, counts (18 policies, schema actions 54), the four role negations, `context has targetCustomers`, `containsAny(context.targetCustomers)`; real-Cedar dev smoke proves PM allow/deny, no-customer deny, mixed-role allow, client allow, forced deny 403, outage 503; `containsAny` verified at build with a documented semantics-identical fallback (per-key `contains(targetCustomer)` loop; `[""]` sentinel denies empty target) | **Yes** — D2, D7; Detailed Handlers py-common fallback (line 985); Security and IAM ("Cedar schema", "Five additive permits", test updates); Open Questions 1; ADR-0050 §7. Build-verify points in §8 |
| T-14 | **I** — Broad `orderReadClient` permit: every client id in the unchanged audiences (CPQ simulator, service-ordering, project-management, orchestration, notifications; service-ordering: own M2M + orchestration) reads all orders, including no-customer orders | Cedar `orderReadClient`; `GALAXY_AUTH_AUDIENCE` | L/M | Audience lists are the registered-system boundary (unchanged); permit grants only the two read actions; no role attribute access for Clients; spec requires machine callers keep full read access; pre-change reads were authentication-only so audience clients already read all orders (no escalation); narrowing to named-client permits is possible later without a contract change | **Accepted residual** — ADR-0050 Decision 3 + alternatives; D5; D7 (§7.3) |
| T-15 | **S** — Broad unrestricted read for users holding none of the scoped roles (including `catalogManager`, other non-order roles, and role-less Cognito users) | `orderReadUnrestricted` (last disjunct); `is_customer_scoped` | L/M | Spec-mandated set ("users holding none of the scoped roles keep full read access"); policy text explicit; roles come from the verified JWT; `customerProjectManager`/`programManager` holders remain scoped unless they also hold one of the four unrestricted roles | **Accepted residual (spec-driven)** — D2, D5, Risks (line 107); proposal Assumptions; ADR-0050 Consequences; recorded for the reviewer and the demo (§7.2) |
| T-16 | **I** — Error body or header leaks order data, customer keys, external ids or counts on refusal | 403/503/404/400 responses and headers | L/M | Refusals built only from `TmfError` (`code`, `reason`, optional `message`, `status`, `referenceError`, `@type`; no exception-text field — tmf.py:99-112); generic reasons (`Forbidden`, `PolicyServiceUnavailable`, `NotFound`, `InvalidInput`); no `X-Total-Count`/`X-Result-Count` on the exception path; loaded rows discarded on deny; correlation id echoed; refusal-integrity tests assert keys ⊆ TMF Error keys, no payload/customer/item substrings, no count headers | **Yes** — D4 step 6; D4 (loaded rows discarded); Error model; Test design hooks (`Security (refusal integrity)`); tmf.py `tmf_error_response`/`map_exception`; spec/contract 403 scenario ("contains no order fields, items, external id or customer reference") |
| T-17 | **R** — Repudiation/audit gap: denials or policy outages leave no trail; success reads leave evidence of nothing | `identity_audit_entry`; request logs | L/L | Denials (`request.denied`, outcome `denied`) and outages (`request.unavailable`, outcome `failed`) write the existing audit row with actor, actor_kind, target `resource[:id]`, correlation id; handler-side `productOrderId` filter refusal calls `policy.record_denial` (target `ServiceOrderCollection`); audit-write failure keeps the request denied (contained 500); success reads write nothing (spec/proposal: no audit change); request logs + correlation id | **Yes** — D4 step 6; Error model table; D8; Detailed Handlers `record_denial` (line 986); failure-recovery row 4. Accepted residual: no success-read audit (§7.5) |
| T-18 | **I** — Secrets or sensitive values in logs, error bodies, events, context or durable step results | Policy helper logs; handler logs; VP/DSQL calls | L/H | No new secret/env/IAM/KMS; M2M secrets and policy store id unchanged (Secrets Manager/stack env); logs carry action, target `resource[:id]`, principal (caller subject), correlation id and `exc_info` of AWS client errors only — never order payload, items, `relatedParty`, customer keys, `assignedCustomers`/`targetCustomers` values, external ids, tokens; no new event, durable execution or step result | **Yes** — D4 step 6; D8; Detailed Handlers "Logging" (line 988); Security and IAM "Secrets"; Configuration. Build-verify `exc_info` and captured log fields (§8.7) |
| T-19 | **I/E** — SQL / command / template injection in scoped queries, projection writes or policy text | List/count SQL, projection helpers, backfill SQL, Cedar text | L/H | Fixed literal SQL fragments and conditions assembled in fixed order; bound `%s` params only (list via `ANY(%s)`); identifiers through `galaxy_common.db` helpers; no f-string SQL, no `eval`/`exec`, no JSONata/template evaluation; Cedar statements are static deploy-time strings; `fields=` is a fixed allow-list post-query projection | **Yes** — D1; Data model §§1–4 ("All SQL is fixed literal text with `%s` parameters ... no f-string SQL, no temp tables"); D6; `db.py` validated identifier helpers; `validation.py` Pydantic boundary |
| T-20 | **T** — Mass assignment on TMF PATCH to change scope or lift read authorization; PATCH moves customer and the old customer's PM still has project access | `PATCH /productOrder/{id}` / `PATCH /serviceOrder/{id}` (`relatedParty`), projection maintenance | L/M | Write path and its field-scoped Cedar decisions unchanged (`manageProductOrder`/`manageServiceOrder`, state guard, closed payload validation); no new patchable field; projection recomputed from the validated payload with the same extraction as validation (`customer_party_ids`); a service-order-only `relatedParty` PATCH does not move scope; audit entry records the field change; moving scope requires an already-authorized write (`orderOperations`/admin, or the pinned intake client) | **Yes** — D1/D5; Data model §2 PATCH point; Data ownership; D5 "Unchanged paths"; accepted Portal limitation (§7.6). Verified no other write path updates `relatedParty` (grep: accept + `update_order_content`) |
| T-21 | **S** — Callback spoofing / forged low-trust callbacks | — | — | **N/A** — this change adds no callback or webhook receiver (all reads are synchronous REST; the only async touch is the existing SQS intake consumer, unchanged). Existing callback surfaces are governed by their own change models | **N/A** — recorded; D5/D8, Integration |
| T-22 | **I/E** — SSRF: user-influenced URL, new outbound call or connector | — | — | **N/A** — no connector, simulator, mapping, registry URL or outbound HTTP call is added or changed; the only calls are the AWS Verified Permissions `IsAuthorized` SDK call and DSQL (IAM-scoped endpoints). No user input reaches a URL | **N/A** — recorded; D5/D8, Integration |
| T-23 | **I** — Prompt injection through tool outputs/documents; agent tool overreach | — | — | **N/A** — `product-ordering` and `service-ordering` expose no MCP tools and no agent calls these reads today; any future tool calling these endpoints with a user's token inherits the handler's policy decision (fail closed, customer-scoped, no order data on refusal); agents never read the tables directly (§2.5) | **N/A** — recorded seam; D5/D8, "MCP and agents" |
| T-24 | **T/D** — DLQ replay / redelivery inconsistency: projection written once, order idempotent, no duplicate or missing rows | Async SQS intake consumer; outbox | L/L | Projection rows are written in the same DSQL transaction as the order row, items, revision link, audit and outbox; a duplicate `external_id` rolls back the whole transaction and returns the original result; transient failure rolls back and redelivery re-creates order+projection atomically; no new queue, DLQ, scheduler or event; GET reads carry no idempotency key (gateway bypass, ICA-13) and are retry-safe | **Yes** — D8; Data model §2 accept points; Workflows (line 909); Events/interfaces ("no new event"); Failure recovery rows 5–7 |
| T-25 | **D** — Projection write contention (OCC) or failure leaves an order committed without scope or the transaction half-done | Accept/PATCH transactions | L/M | Order row update, projection delete/inserts, revision recopy and audit/outbox share one transaction; OCC conflicts (`40001`/`OC000`) retried whole-transaction (≤5, jittered); exhaustion → TMF 503; rollback keeps content and projection identical; per-order keys (no hot shared row) | **Yes** — D8; Data model §2 ("OCC and consistency" line 831); `db.transaction` (db.py:259-311); Failure recovery row 6 |
| T-26 | **S** — Decision race: assignment/role/customer changes concurrently with an in-flight read; time-of-check/time-of-use between gate and item decisions | Gate item decisions; load+keys transaction | L/L | Both decisions fail closed; each decision re-reads the directory; load + effective keys read in one transaction snapshot; an assignment change takes effect at the next decision (documented semantics); a concurrent `relatedParty` PATCH cannot widen a decision that already denied and any race is bounded to one request | **Yes** — D4 ("Repeatable-Read transaction ... consistent snapshot"), D8, Integration ("decision-time ... no cache"); accepted timing residual (§7.10). Snapshot isolation wording verified at build (§8.12) |
| T-27 | **I** — Existence oracle via spec-mandated 403 vs 404 (order id, cancellation id, decomposition run) for an authenticated scoped caller | Single/sub-resource reads; decomposition path | L/L | Spec requires 404 unknown vs 403 existing-out-of-scope; refusal bodies carry no data or counts; only existence (not content, customer, items) is distinguishable; `productOrderId` filter is the one place both are 403 (T-4) | **Accepted residual (spec-mandated)** — D4 step 4, Security and IAM ("No enumeration beyond the spec"); proposal/identity spec scenarios; recorded (§7.1) |
| T-28 | **D** — Policy-service throttling/latency amplified by two decisions per single read; read-path DoS or cost | `authorize()` calls; VP quota | L/L | Gate failure aborts before load; 3 s timeout, no retry; budgets assert ≤1 (collection) / ≤2 (single) VP calls and ≤8 DSQL round trips; VP is request-priced, no standing resource; 503 on throttling (fail closed) | **Yes** — NFRs (latency, policy decisions per read, query budgets); D8; Failure recovery row 1; Risks (line 104) |

## 4. Galaxy-specific checks

| Check | Result |
|---|---|
| **SSRF via registry URLs** (allowlist; block private, link-local, metadata ranges) | **N/A — no new surface.** No connector, system registry entry, simulator, mapping or outbound HTTP call is added or changed; the integration hub, JSONata and its SSRF guard are not on this path. The only network calls are AWS SDK Verified Permissions (`IsAuthorized`, policy store ARN-scoped IAM) and Aurora DSQL (IAM-auth connector, existing). No request value reaches a URL. T-22 |
| **Callback spoofing** (HMAC or OAuth, replay protection) | **N/A — no callback added.** All eight reads are synchronous REST; the only async touch is the existing SQS intake consumer (queue-policy boundary, unchanged) which now writes the projection in its existing transaction. No new route accepts a callback payload. T-21 |
| **IDOR / PM scoping via Verified Permissions** | **Covered.** A customer-scoped caller (`customerProjectManager` or `programManager`, none of `admin`/`orderOperations`/`integrationEngineer`/`internalReadOnly`) passes the collection gate (`orderReadScopedCollections`) and gets rows only via the `customer_key = ANY(%s)` projection predicate; direct/sub-resource reads pass a second policy decision on the record with `targetCustomers` from the projection and the permit requires `context has targetCustomers && context.assignedCustomers.containsAny(context.targetCustomers)`; no-customer orders have an empty target set → implicit deny; decisions fail closed (403 deny / 503 outage). The scoped definition is implemented once in Cedar and once in the shared py-common predicate with the identical role partition (T-7). Program-manager union resolved by the delivered `directory.customer_scope` (own + supervised). Enforcement is in Verified Permissions + handler SQL, not in the UI (Portal reads stay under the API rule). T-1/T-2/T-3/T-4/T-5/T-7/T-8 |
| **Prompt injection through tool outputs and documents; agent tool overreach** | **N/A — no agent/MCP surface for these reads.** `product-ordering` and `service-ordering` expose no MCP tools (only `services/project-management/mcp/tool-manifest.json` exists); no ADK agent calls these read endpoints; reads are deterministic policy + SQL, no LLM in the path. Any future tool calling these APIs with a user's token goes through the same handler decision and cannot bypass it; agents never read the tables directly (AGENTS.md §2.5). T-23 |
| **Secrets in durable step results, logs or events** | **Covered (build-verify).** No durable execution, step result or event is added or changed (reads emit no event; existing outbox unchanged; no new queue). No new secret/env/KMS/IAM role; M2M client secrets and `GALAXY_VP_POLICY_STORE_ID` stay where they are. Policy/refusal logs carry action, target `resource[:id]`, principal subject and correlation id only — never order payload, items, `relatedParty`, customer keys, `targetCustomers`/`assignedCustomers` values, external ids or tokens; the caught VP exception is logged via `exc_info` (AWS client error details, not the context map) — verified in review (§8.7). `identity_audit_entry` stores actor/target/action/outcome/correlation id, no order data. T-18/T-17 |
| **Mass assignment in TMF PATCH** | **Covered.** Neither contract gains a writable field; `ProductOrderUpdate`/`ServiceOrderUpdate` allow-lists, state guards (`acknowledged`/`inProgress`), null checks and field-scoped Cedar decisions are unchanged. `relatedParty` is the only existing patchable field that changes scope; the projection is recomputed from the validated payload with the same extraction as `validation.customer_party_ids` (so a payload that parses to no customer yields zero rows, fail closed); the audit entry records the change; a service-order `relatedParty` PATCH does not alter scope. No mass assignment of `product_order_id`, `inherited` or projection columns is possible (not in any contract). T-20 |
| **DLQ replay safety (idempotency)** | **Covered.** No new queue, DLQ, scheduler or event. The existing async intake consumer writes `product_order_customer` inside the same transaction as the order row/revision link/outbox; a duplicate `external_id` rolls back (unique guard) and returns the original result; a transient failure rolls back so the redelivery re-creates order + projection exactly once. GET reads bypass the idempotency gateway (ICA-13) and are retry-safe; a replayed read recomputes the decision from current state. Existing outbox/sweeper untouched. T-24 |
| **Unsafe deserialization / eval / template evaluation** | **Covered (no new surface).** JSON request bodies are validated by the existing Pydantic v2 boundary; no pickle/`eval`/`exec`/JSONata/expression engine on any path; Cedar statements are static deploy-time strings; `fields=` is an allow-list. T-19 |
| **Least-privilege IAM / `cdk-nag`** | **Covered (no change).** No new IAM role, user, secret, queue, table, scheduler, URL or policy store; `verifiedpermissions:IsAuthorized` remains scoped to `policyStoreArn`; `GALAXY_POLICY_FORCE_FAIL` is never set by a stack (stack tests assert its absence); the five new permits are static `CfnPolicy` strings in the existing store. Build-verify cdk synth/cdk-nag and stack tests (§8.9). T-10/T-13 |

## 5. Explicit handoff coverage checklist

Every item the handoff asked to examine explicitly, with coverage and location.

| # | Item | Covered? | Where / finding |
|---|---|---|---|
| 1 | Disclosure through scoped totals/`X-Total-Count` or state filter | **Yes** | T-2; D1/D4; Data model §3 (`count_from`/`select_from` shared predicate, bound `ANY(%s)`, same param prefix) |
| 2 | Sub-resource bypass (relationships/cancellations/decomposition) | **Yes** | T-3; D4 step 4; handlers table rows 3, 4, 7, 8; `ServiceOrderDecomposition` type + permit |
| 3 | Service `productOrderId` filter as an existence oracle (unknown and out-of-scope look identical) | **Yes** | T-4; D4 step 5; row 5 (403 for both; `record_denial`; no orders/count); contract description; spec scenario |
| 4 | No-customer orders hidden from scoped callers | **Yes** | T-5; D1/D4/D8; empty `targetCustomers` set denies; zero rows hidden; hidden from collections |
| 5 | Transactional-revision inheritance | **Yes for security; partial for grant** | T-6; D1; Data model §§1–2; advisory TM-01 (§6) for zero-row revisions after parent PATCH and the 4-hop PATCH recopy bound (fail closed) |
| 6 | Mixed-role precedence | **Yes** | T-7; D2/D3; Cedar `orderReadUnrestricted` first disjunct + scoped permits negate the four roles; `is_customer_scoped` identical; stack tests |
| 7 | Assignment/role change timing (next request; role needs fresh token) | **Yes** | T-8; D4/D8; `directory.customer_scope` per decision; identity spec scenarios; Integration "Identity resolution" |
| 8 | Fail-closed policy outage on gate and item decisions | **Yes** | T-9; D4 steps 2/4; D8; Error model; Failure recovery; policy.py fail-closed path; advisory TM-02 only for the handler-side directory-failure status wording |
| 9 | Projection tampering / cross-component write boundary (read-only join, shared cluster, IAM `DbConnectAdmin`) | **Partial — accepted residual** | T-10; ADR-0049; Data model §4; §7.4 (IAM has no table-level write separation; enforced by code ownership/tests) |
| 10 | Missing projection row fails closed | **Yes** | T-11; D8; Failure recovery row 5; backfill idempotence |
| 11 | Backfill correctness | **Yes, bounded** | T-12; Data model §1 (SQL verified against `validation.customer_party_ids`); §7.8 (3,000-row limit, 4-hop depth, fail closed) |
| 12 | Policy-store validation OFF and `containsAny` fallback semantics | **Yes (build-verify)** | T-13; D2/D3/D7; Detailed Handlers fallback (line 985); §8.2, §8.11; advisory TM-04 in §6/§8 |
| 13 | Broad `orderReadClient` permit versus named-client permits | **Accepted residual (spec-driven)** | T-14; ADR-0050 Decision 3 + alternatives; §7.3 |
| 14 | Error bodies/headers leaking order data or counts | **Yes** | T-16; D4 step 6; Error model; refusal-integrity tests; `TmfError` has no exception-text field |
| 15 | Audit completeness (denied/failed entries with correlation id; success reads write nothing) | **Yes** | T-17; Error model table; `authorize()` `_write_audit_entry` (policy.py:187-207, 368-392); `record_denial`; §7.5 |
| 16 | Log fields | **Yes (build-verify)** | T-18; Detailed Handlers "Logging"; §8.7 (captured log output; `exc_info` check) |
| 17 | No secrets added | **Yes** | T-18; Security and IAM "Secrets"; Configuration; no new env/secret/KMS/IAM in the design |
| 18 | No SSRF / new outbound call | **Yes (N/A)** | T-22; D5/D8; Integration ("External systems: none touched") |
| 19 | Mass assignment in `relatedParty` PATCH | **Yes** | T-20; D5; Data model §2 PATCH point; accepted Portal limitation §7.6 |
| 20 | Prompt injection / agent tool overreach (no MCP tools or agents today) | **Yes (N/A)** | T-23; D5/D8 "MCP and agents"; seam recorded |
| 21 | DLQ replay (no new queue/event) | **Yes** | T-24; Data model §2 accept; Events "none new in this change"; GET bypasses idempotency |

## 6. Findings

No blocker or major. Three minor findings, all advisory (non-blocking,
disposition `advisory`), owned by the artifact owner.

**TM-01 (minor, advisory, owner `technical-designer`) — zero-row inheriting
revisions and the 4-hop PATCH recopy bound.**
`design.md` Detailed design › Data model §2 (lines 808-809, 829): the PATCH
recopy only touches a revision whose rows are *non-empty and all
`inherited = true`*, and bounds the walk at `max_depth = 4`, while the accept
path deliberately allows a revision with no own customer reference to end up
with zero rows when its supplemented order has no customer (line 816), and the
requirement says "A revision that carries no customer reference of its own MUST
belong to the customer of the order it supplements"
(`specs/product-ordering/spec.md:85`). Counterexample: order `po-n` has no
customer and transactional revision `po-rn` carries no `relatedParty` (legal
today, `accept.py` transactional revisions have no customer guard); both get
zero projection rows. An authorized writer then `PATCH relatedParty` on
`po-n` to `customer-b`: `po-n` gets rows `[customer-b]`, `effective_keys` is
non-empty, but `po-rn` has zero rows so `recopy_inheriting_revisions` skips it
(and does not enqueue it for its own descendants) — `po-rn` stays 403/absent
for a `customer-b` PM although the requirement says it belongs to
`customer-b`. The same cap leaves a revision deeper than 4 hops below a
patched order un-recopied, and the note in line 776 ("runtime accept/PATCH
handle any depth") is inaccurate for PATCH (only accept copies the direct
parent's current rows; the PATCH walk stops at 4). This is **fail closed** —
no unauthorized disclosure, only a loss of authorized visibility in an edge
case — which is why it is advisory, not blocking.
Fix guidance: treat a revision with zero rows as inheriting when it carries no
customer reference of its own (check the loaded payload with
`customer_party_ids`, or persist an inheritance marker at accept/backfill), and
either walk the revision graph until exhausted (with a visited set) or state
the bound as an explicit limitation in the requirement/runbook and drop the
"any depth" claim from line 776. Add test hooks: (a) parent of a no-customer
order gets a customer → its no-own-reference revision becomes readable and
counted; (b) a five-hop revision chain under a patched root. Either fix in the
LLD before build or fold into a build task (test plan line 1134); the threat
model's security coverage of T-6 is unaffected.

**TM-02 (minor, advisory, owner `technical-designer`) — pin the handler-side
directory-failure and `record_denial` failure responses.**
`design.md` Failure recovery row 3 says a directory failure inside
`authorize`/`customer_scope` fails closed with "403 or 503 path, never open",
and Error model line 1115 maps policy unavailability to 503
`PolicyServiceUnavailable`. When the handler's own
`customer_scope_for_reads` read (or `record_denial`'s audit write) fails, the
actual response is whichever `map_exception`/handler path catches it — likely
503 `ServiceUnavailable` for a DSQL `OperationalError`, and the existing
contained 500 for an audit-write failure (TM-05). Everything fails closed (no
security gap), but the status/reason should be pinned in the Error model and
asserted with a test so the refusal contract and the audit expectation are
deterministic. No design rework; a test hook and one error-model row.

**TM-03 (minor, advisory, owner `technical-designer`; build may also close) —
keep the dedicated `targetCustomers` context authoritative over
`extra_context`.**
`design.md` line 984 adds the dedicated `target_customers` parameter to
`authorize()` and line 985 states `targetCustomers` "is not accepted through
`extra_context`". In the delivered `authorize()` the `extra_context` loop runs
after the dedicated context keys (policy.py:315-316), so a call site passing
`extra_context={"targetCustomers": ...}` would overwrite the dedicated value.
No request input reaches `extra_context` today (all call sites are internal
handlers), so there is no exploit; the guard is for future call sites. Apply
the dedicated key after the `extra_context` merge (or reject `targetCustomers`
in `extra_context` with a loud error) and add a unit test asserting the
dedicated value wins / the key is rejected. No design rework.

**TM-04 (minor, advisory note, recorded in §8) — `containsAny` build
verification and the fallback `""` sentinel.**
The empty-target fallback (`keys = sorted(set(target_customers)) or [""]`,
line 985) relies on no `identity_customer_assignment.customer_key` ever being
`""`; assignment creation requires the customer to exist in
`identity_demo_customer` (identity-access `assignments.py:144-161`) and the
seeded keys are non-empty — verify in the build/test fixture. Also verify
`containsAny` on sets against real Verified Permissions at dev smoke as the
design's Open Question 1 already requires (one constant switch to the
`.contains(targetCustomer)` fallback with identical semantics). Not a design
gap.

## 7. Accepted residuals (recorded, not defects)

1. **Existence oracle by spec design (T-27).** An authenticated scoped caller
   can distinguish "exists but out of scope" (403) from "unknown" (404) for
   order/cancellation ids and decomposition runs, because the identity-access
   and ordering specs require that distinction ("unknown ids remain 404",
   "existing-but-out-of-scope 403"). Content, customer, items and counts are
   never disclosed; the `productOrderId` filter deliberately collapses both to
   the same 403 (T-4).
2. **Broad access for users holding none of the scoped roles (T-15).**
   `catalogManager`, other non-order roles and role-less Cognito users satisfy
   `orderReadUnrestricted` and read all orders, including no-customer orders.
   This is the spec-mandated set (proposal assumption, ADR-0050 Consequences);
   the policy text is explicit and verified by the stack tests.
3. **Broad `orderReadClient` permit (T-14).** Any client id in the unchanged
   `GALAXY_AUTH_AUDIENCE` lists (product-ordering: CPQ simulator,
   service-ordering, project-management, orchestration, notifications;
   service-ordering: own M2M, orchestration) reads all orders. This reproduces
   the pre-change authentication-only posture (no escalation for those
   clients); the audience lists are the registered-system boundary; narrowing
   to named-client permits is a future tightening that needs no contract change
   (ADR-0050 alternatives).
4. **Shared-cluster write isolation is by code ownership (T-10).** Both
   components hold `dsql:DbConnectAdmin` on the shared Foundation cluster, so
   IAM cannot stop `service-ordering` from writing `product_order_customer` or
   reading another component's tables. The design constrains it to a read-only
   join on the narrow projection (ADR-0049; Data model §4); enforced by code
   ownership, review and tests (build-verify §8.6).
5. **No success-read audit (T-17).** Success reads write no `identity_audit_entry`
   (only denials and 503s are audited); audit changes are out of scope. Access
   can be reconstructed from the platform request logs/CloudWatch and from
   denial rows; this is the delivered posture.
6. **Portal hierarchy limitation (T-20).** `PATCH relatedParty` on a
   project-linked order moves scope; the old customer's PM then gets 403 from
   the Portal `HierarchyPanel` `GET /productOrder/{id}` while the project stays
   with the old customer. Write path out of scope; recorded in proposal Out of
   scope and design Accepted limitations.
7. **No customer search filter / no UI / no order contents (rows 30/31 out of
   scope).** No new fields, endpoints, roles or UI routes.
8. **Backfill bounds (T-12).** The single-statement DML backfill is sized for
   existing data (dev: 121 own-customer rows + inherited rows); a populated
   cluster above DSQL's 3,000-row transaction limit needs the documented
   id-range chunking; revision chains deeper than 4 hops are not backfilled;
   any missed row fails closed (hidden from scoped callers).
9. **Projection write contention (T-25).** Concurrent `PATCH relatedParty` /
   accept writes conflict on the order row and are retried whole-transaction
   (≤5, jittered); exhaustion returns 503, never divergence.
10. **Read-time scope timing (T-26).** Scope is decided at read time from the
    projection and assignments; a read already in flight when a concurrent
    `relatedParty` PATCH or assignment change commits may reflect the
    pre-commit scope for that one request. Assignment changes take effect on
    the next decision; role changes require a fresh token (delivered). No
    stale grant beyond the in-flight request.
11. **Policy-store validation OFF / `containsAny` build-verify (T-13, TM-04).**
    Reference-only schema as delivered; policy/schema correctness proven by
    stack-test assertions and real-Cedar dev smoke; `containsAny` support
    confirmed at build with a semantics-identical fallback (per-key loop; up to
    N denied audit rows on an all-deny with N distinct customer keys).
12. **Out-of-scope non-order config reads.** `GET /intakeRoutingRule*` and
    `GET /contractedValueValidationRule*` in product-ordering remain
    authentication-only as delivered; they carry routing/validation rule
    configuration, not order data, and are not modified by this change
    (services/product-ordering/src/product_ordering/intake_rules.py:424-510,
    571-661).
13. **Policy outage is a 503 by design (T-9/T-28).** Reads of both components
    depend on Verified Permissions and the identity directory; an outage
    fails closed and costs one extra `IsAuthorized` per single read (request
    priced, no standing charge). Accepted per the platform authorization rule.

## 8. Build-verification points (carried into `factory/review-security.md`)

1. **Cedar text and schema.** The five new permits in `infra/lib/identity-stack.ts`
   are byte-identical to design.md lines 1034-1087 (VP names `name/orderRead…`),
   all new User permits carry `principal is User`, `orderReadClient` is the only
   new Client permit (`principal is Client`, no `principal.roles` access),
   `orderReadUnrestricted` matches the four roles or neither scoped role, the
   scoped permits carry all four role negations, the record permits require
   `context has targetCustomers && context.assignedCustomers.containsAny(context.targetCustomers)`;
   schema gains the two actions (`appliesTo` principal/resource types) and the
   three entity types; `validationSettings.mode` stays `OFF`; `productOrderAuditReadAccess`
   (`viewProductOrderData` on `ProductOrderAudit`) and every other permit are
   unchanged; no policy is added to the component stacks or
   `identity-access-stack.ts`; policy count 18, role-keyed 15, `action ==` 12,
   schema actions 54 as the stack tests assert.
2. **Real-Verified-Permissions smoke.** PM allow on assigned collection/record,
   PM deny out-of-scope and no-customer, `pm-ops` (mixed role) allow on all,
   `catalogManager`/role-less allow (spec), Client allow, forced deny → 403,
   policy outage (`GALAXY_POLICY_FORCE_FAIL`, never set by a stack) → 503;
   `containsAny` confirmed (or the fallback switch proven with the `.contains`
   permits and the `[""]` sentinel; verify no assignment key is empty).
3. **Handler order and counts.** Per handler: parse/validate (400/404, 0 VP
   calls, 0 SQL) → gate decision (collection type, no target) → load + effective
   keys in one transaction (404 unknown) → item decision (record type,
   `resource_id`, sorted distinct `targetCustomers`, `{"set": []}` when empty)
   → data. Exactly 1 VP call per collection read, 2 per single/sub-resource
   read; no order-load SQL when the gate fails; gate outage returns 503 before
   load; item outage returns 503 with loaded rows discarded.
4. **Refusal integrity.** Every 403/503 (all eight operations): body keys ⊆
   TMF `Error` keys; no order id/payload/external id/customer key/item id
   substring; no `X-Total-Count`/`X-Result-Count`; `X-Correlation-Id` echoed;
   matching `identity_audit_entry` row (`request.denied` / `request.unavailable`,
   target `ProductOrderCollection`/`ServiceOrderCollection`/`ProductOrder:<id>`/
   `ServiceOrder:<id>`/`ServiceOrderDecomposition:<id>`, caller subject,
   correlation id); success reads write no audit row; the three auth-only-pinning
   tests (`tests/contract/test_service_ordering_contract.py::test_service_ordering__any_authenticated_caller__can_read`,
   `tests/security/test_product_ordering_security.py::test_d_reads_require_no_cedar_but_a_token`,
   `tests/security/test_service_ordering_security.py::test_d_reads_require_no_cedar_but_a_token`)
   and `services/service-ordering/tests/test_router.py::test_reads_require_no_cedar_call`
   are updated; 0 tests remain asserting 200 under a policy deny.
5. **SQL and projection.** All query text is fixed literals with `%s` bound
   params (`customer_key = ANY(%s)`; no f-string SQL; `fields=` never in SQL);
   `count_from` and `select_from` share the condition list and param prefix
   (`state`, `productOrderId`, `EXISTS`); empty scope short-circuits 200/0/0
   (with a filter: 403); service predicate casts `c.product_order_id::text =`
   `service_order.product_order_id`; projection helpers (`replace_order_customers`,
   `copy_order_customers`, `list_order_customers`, `list_order_customer_rows`,
   `recopy_inheriting_revisions`) are parameterized; accept (sync and async via
   `_accept_core`) and PATCH write the projection in the same transaction; a
   rollback leaves no orphan rows; `service-ordering` never writes
   `product_order_customer` and never reads `product_order`/`order_payload`
   (grep + tests).
6. **Migrations.** `0037`–`0040` exist in `services/product-ordering/migrations/`
   and byte-identically in the bundled migrations lambda (parity test; bundle
   counts 42 files / 25 DDL / 18 async waits / `applied: 42`); `0037` has the
   composite PK, FK to `product_order(id)` without cascade, no `id` column;
   `0038` is a separate `CREATE INDEX ASYNC` on `customer_key`; `0039`/`0040`
   are DML-only, one `;` per file, no `%`, exact extraction per
   `validation.customer_party_ids`, guarded `jsonb_array_elements`, `SELECT
   DISTINCT`, `ON CONFLICT (product_order_id, customer_key) DO NOTHING`; idempotent
   re-run; dev counts 121 own rows + inherited rows; no service-ordering
   migration.
7. **Logs and secrets.** No secret/env file changed; `git grep -nE
   "(api[_-]?key|secret|password|token)\s*[:=]"` clean for this change's files;
   captured refusal logs contain action, target `resource[:id]`, principal and
   correlation id, and no order payload, `relatedParty`, customer keys,
   `assignedCustomers`/`targetCustomers` values or external ids; the logged
   VP exception `exc_info` contains no context map values; `identity_audit_entry`
   rows contain no order data.
8. **Dependencies.** No new Python/TS dependency is specified by the design;
   run `npm audit --omit=dev` and `uvx pip-audit` where lockfiles exist and
   report high/critical findings (no dependency change expected).
9. **Infra.** `cdk synth` + `cdk-nag` clean; no new env, IAM action, secret,
   queue, DLQ, scheduler, table, policy store, URL or Lambda in
   `product-ordering-stack.ts`/`service-ordering-stack.ts`; `GALAXY_VP_POLICY_STORE_ID`
   and `verifiedpermissions:IsAuthorized` on `policyStoreArn` still present;
   `GALAXY_POLICY_FORCE_FAIL` absent from both stacks' environments; audiences
   unchanged; migration custom resource `contentHash` still triggers on the
   bundled `sql/` change.
10. **Frontend.** No UI file changed; no token storage (`localStorage`) or
    `dangerouslySetInnerHTML` change; Portal `HierarchyPanel` keeps calling
    `GET /productOrder/{id}` (no token or auth change in the browser).
11. **Tests and traceability.** Every scenario in the three spec deltas maps to
    a passing test in `factory/test-report.md`; new contract/security suites
    include the handoff's refusal-integrity, oracle, totals/state, revision
    inheritance, mix-role, timing, outage and audit assertions; `pm-empty`
    200/0/0; `productOrderId` unknown and out-of-scope produce the identical
    403 body/status with no count; `PATCH relatedParty` moves order + service
    orders and the service-order-only PATCH does not; `GET /auditRecord`
    unchanged (PM 403 even when assigned).
12. **DSQL snapshot consistency.** Verify that the two reads inside one
    `db.transaction` (load order + effective-customer lookup) observe a single
    DSQL snapshot (the helper sets no isolation level; DSQL's snapshot
    isolation is the basis of the design's "consistent snapshot" claim at
    line 931). If they can observe different snapshots, the decision still
    fails closed (a scoped caller is allowed only by the customer set they are
    assigned to) — reword the claim or confirm the guarantee in review.
13. **TM-01/TM-02/TM-03 are checked in the code review** (recopy predicate and
    depth; handler-side directory-failure status/audit mapping; dedicated
    `targetCustomers` not overridable via `extra_context`) and closed when the
    fix is verified.

## 9. Verdict

**PASS.** All required mitigations the security standards and Galaxy-specific
checks require for this change are present in the design: every order read
(collection, single, sub-resources of both components) is gated by a
fail-closed Verified Permissions decision before any load, customer-scoped
callers are restricted by a Cedar record decision on the order's effective
customer set plus a matched SQL row filter for counts and pages, no-customer
and out-of-scope reads return a TMF-shaped 403 with no data and no counts,
revision inheritance and service-order read-time binding are materialized in
the owner-only projection maintained in the write transaction with an
idempotent backfill, the eight read contracts document 403/503 only, audit
history and all write/UI/agent surfaces are unchanged, and no new secret, IAM
grant, outbound call, event, queue, callback or agent surface is introduced.
The three minor advisories (§6) are fail-closed / future-safety items with
named owners and no blocker or major finding; they are recorded for the
`technical-designer` (and build) and do not change the PASS verdict. The
accepted residuals (§7) are spec-mandated or delivered posture and are
recorded; build verification (§8) is the gate for `factory/review-security.md`.

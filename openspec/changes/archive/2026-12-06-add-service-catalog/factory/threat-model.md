# Threat model: add-service-catalog

Reviewer: security-reviewer. Inputs: design.md (HLD+LLD), OpenAPI/AsyncAPI contracts, ADR-0005/0006/0007, AGENTS.md §8.6.
**Verdict: PASS** (no blocker/major). Four minor hardening findings (TM-SC-1..4) routed to `technical-designer`; none changes the architecture.

## 1. Assets and data classification

| Asset | Class | Notes |
|---|---|---|
| Service specs, decomposition rules, fulfillment patterns | Internal, non-PII; **integrity-critical** (drive every order's plan) | Tampering = wrong fulfillment for all orders |
| Dry-run records (pattern id, sha256, principal sub) | Internal; Cognito `sub` only | Gate for publication |
| Caller bearer token (forwarded to product-catalog) | **Secret, request-scoped** | Never persisted/logged |
| Service-catalog M2M client secret | **Secret** | Secrets Manager only, scoped IAM |
| Events (3 state-change types) | Internal | ids/states only, no pattern content |
| Customer/order data | None handled | No orders, no PII in this component |

## 2. Trust boundaries and entry points

- Public: HTTP API (Cognito JWT, handler-side), 15 routes; no callback/webhook, no simulator, no CPQ M2M entry.
- Outbound: product-catalog (fixed config URL, forwarded token), hub publish (M2M), Cognito/VP, DSQL (IAM). No integration-hub outbound; call-step `system` values are names only (no URL fetched).
- Agents/MCP: none delivered (future `catalog-design`; mutation tools must require `manageServiceCatalog` + confirmation). UI: none.

## 3. STRIDE

| # | Threat | Element | L/I | Required mitigation | Covered? |
|---|---|---|---|---|---|
| S1 | Forged/expired/wrong-audience token | all routes | M/H | `galaxy_common.auth` JWT verify, TMF 401 | Yes: HLD Security, error table |
| S2 | Another component's publish identity spoofed | hub publish | L/H | Publish binding pins `sourceComponent=="service-catalog"`; smoke test as other source → 403 | Yes: D7, Security & IAM |
| S3 | Forwarded user token replayed to a rogue host | ProductCatalogClient | L/H | Fixed `GALAXY_PRODUCT_CATALOG_URL` (HTTPS, stack output), no redirects, id regex, token never from payload | Yes: Handlers › client. See TM-SC-3 (id `..`) |
| T1 | Mass assignment via PATCH/POST | all mutations | M/H | Pydantic `extra="forbid"`, PATCH allow-list, `serviceRole`/lifecycle immutability | Yes: Input hardening, rc-4/5 |
| T2 | Publish content differing from dry-run content | pattern publish | M/H | SHA-256 of canonical content, hash equality at publish, OCC row write; CT-5 | Yes: ADR-0006, CT-5 |
| T3 | Write-skew yields two active rules / active rule on retired spec | guard rows | M/M | G1–G3 shared-row writes; CT-1..3 | Yes: D9, LLD |
| T4 | SQL injection | repository | L/H | Parameterized SQL only; UUID ids; `ANY($targets)` bound | Yes |
| R1 | Repudiation of catalog edits / dry run / publish | mutations | M/M | Cedar deny audited; dry run stores `created_by`; state events with correlationid | Partial: no per-edit actor on rule/pattern/spec rows (only structured logs). Accepted for showcase (minor, noted) |
| I1 | Token or secret in logs/events/step results | client, logs, outbox | M/H | Redaction filter, `assert_no_secrets` on outbox, no durable steps here | Yes (needs test; TM-SC-3 note) |
| I2 | Credentials stored in pattern content | pattern `parameters`/strings | M/M | `SecretShapedValue` validator | Partial → TM-SC-1 |
| I3 | Any authenticated user (incl. PM, M2M) reads internal patterns | GET routes | M/L | Reads auth-only (matches product-catalog). Internal non-PII | Accepted (record) |
| I4 | Error messages echo ids/names | errors | L/L | Names only; no token/stack | Yes. Consumers must escape on render |
| D1 | Oversize/complex pattern or evaluate body | validator, expander, evaluate | M/M | 200 steps, 256 KB, ≤500 items, ≤100 sites, API GW limit, anchored regexes | Yes for patterns; evaluate bounds not stated → TM-SC-2 |
| D2 | Guard-row / hot-row contention starves retire/activate | rule_head, spec row | L/M | OCC retry ≤5 jittered → 503; mutation needs `serviceDesigner` (insider only); API GW throttle | Yes (acceptable) |
| D3 | `dry_run` table growth by repeated edit+dry run | `service_catalog_dry_run` | L/L | Upsert on (pattern, hash) bounds repeats only | Partial → TM-SC-4 |
| D4 | product-catalog outage blocks rule save | rule save | M/L | 3 s timeout, no retry, 503, reads unaffected | Yes |
| E1 | `catalogManager` or PM performs catalog mutation | mutations | M/H | Cedar `manageServiceCatalog` only to `serviceDesigner` (+admin); fail closed; smoke test catalogManager-only → 403 | Yes. Action registration: TM-SC-5 (hygiene) |
| E2 | Dry run side effects (outbound call / event) | dry run | L/H | `DryRunService` constructed with Repository+KnownSystems only; unit test on signature | Yes: ADR-0006 |
| E3 | Rule/pattern content executed as code | evaluator, validator | L/H | Typed predicates eq/in/between, no JSONata, no eval; `parameters` literals | Yes: ADR-0007, Injection note |

## 4. Galaxy-specific checks

| Check | Result |
|---|---|
| SSRF via registry URLs | N/A now: no caller-supplied URL fetched; product-catalog URL is stack config; call-step `system` is an allow-list name (`^[a-z][a-z0-9-]{0,31}$`). The SSRF guard belongs to change 7, which swaps the `KnownSystems` provider; `system` there must still resolve only to validated registry hosts. |
| Callback spoofing | N/A: no callback/webhook endpoints. |
| IDOR | No per-customer data. Catalog is global; PM-to-customer scoping does not apply. Ids parsed as UUID, non-UUID → 404. |
| Prompt injection / agent overreach | No agents here. Pattern `name`/`description`/messages are free text that the future `catalog-design` agent will read: treat as untrusted. Mutation tools need `manageServiceCatalog` plus human confirmation (already stated). |
| Secrets in durable results/logs/events | No durable functions. Outbox payload scanned; events carry no pattern content. Pattern-content secrets: see TM-SC-1. |
| Mass assignment in TMF PATCH | Covered (T1). |
| DLQ replay safety | No consumers. The sweeper republishes the same envelope id (idempotent for listeners). |
| JSONata / DSL injection | None reachable: no JSONata; DSL is Pydantic-validated data; `mappingId` opaque; regexes anchored and bounded. Pattern strings are later passed by orchestration to connectors, so downstream changes must treat `operation`/`parameters` as data and not interpolate them into templates or SQL. |
| Pattern content abuse | Bounded by limits; durations ≤ P365D prevent unbounded waits; no unknown properties. |
| Forwarded token (ADR-0005) | Acceptable. Token goes only to the fixed HTTPS host, with no redirects and no retries. A 401/403→503 mapping avoids leaking upstream authz detail and cannot be abused to bypass checks (it fails closed). |

## 5. Findings (all minor, owner `technical-designer`; resolve in the LLD or flag as build requirements)

- **TM-SC-1 Secret-shaped validator is narrow.** The design (design.md:750-752) matches key names plus AWS key, PEM, Bearer and JWT prefixes. It scans only `parameters`, `name`, `operation` and `taskType`. It misses `description`, `mappingId`, `eventType`, `assigneeRole`, `system` and `parameters` keys such as `pwd`. It also misses plain high-entropy values under innocuous keys. Fix guidance: scan every string in the document, add `pwd|private[-_]?key|bearer`, add a high-entropy check, and state it is best-effort. Registry-referenced auth is the real control.
- **TM-SC-2 `evaluate` bounds unstated.** The route is auth-only and open to M2M callers. State max characteristics, string length and sites (≤100) in the contract, and reject over-limit input with 400.
- **TM-SC-3 Product spec id regex allows `.` and `..`** (design.md:870). The id is placed in the forwarded request path, so `..` may be normalised by an intermediary. Require UUID or reject dot-only segments, and percent-encode. Also add a test that the Authorization header is absent from logs and exceptions.
- **TM-SC-4 `dry_run` growth is unbounded across edits.** Keep only the latest N hashes per pattern (prune on insert) or delete on content PATCH. This is low risk because only a `serviceDesigner` can write.
- **TM-SC-5 (hygiene) Register `manageServiceCatalog` in `buildCedarSchema()`** (identity-stack.ts:637). VP validation mode is OFF (identity-stack.ts:204), so this is not functional, but the reference schema should match. Owner for the build: `devops-engineer`.

## 6. Mitigations that need build-stage verification

CT-1..CT-7 including mutation checks; the catalogManager-only → 403 smoke test; the cross-source publish → 403 smoke test; a redaction test for the forwarded bearer token; the `DryRunService` constructor-signature test; `GALAXY_POLICY_FORCE_FAIL` unset in the deployed env; cdk-nag clean; IAM as listed (no `PutEvents`, secret ARN scoped).

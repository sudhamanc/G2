# Threat model: add-service-ordering

Mode: `threat-model` (post-LLD). Inputs: `proposal.md`, `design.md` (HLD D1–D14 +
LLD §1–§12), `specs/service-ordering/spec.md` (30 scenarios),
`contracts/openapi/service-ordering.yaml` (Redocly-clean, 10 operations),
`contracts/asyncapi/service-ordering.yaml` (AsyncAPI-clean, 5 produced + 4
consumed event types), `docs/adr/0010-service-ordering-catalog-and-order-consumption.md`,
AGENTS.md §7/§8.6 (binding). Precedents: the archived product-ordering threat
model (TM-PO-01/02 closures, AR-1…AR-7), the service-catalog threat model
(TM-SC-1..5) and the product-catalog threat model (TM-01…T-22). The component
reuses `galaxy_common.auth` / `tmf_handler` / `policy.authorize` /
`IdempotencyGateway` / `OutboxWriter` / `HubPublisher` / `resolve_correlation_id`
as-is, so those closures are inherited; this model verifies the inheritance and
models what is new (the TMF641 surface, the dual decomposition entry over
`decomposition_run UNIQUE(product_order_id)`, the state machine, revision and
cancellation propagation with per-item monotonic PONR facts, the whole-order
committed-400 failure path, the hub-delivered async consumer, and the async
channel's IAM-only trust note flagged in HLD Security / LLD §9 for this review).

Foundation claims verified in code for this model (also verified in the archived
product-ordering threat model, re-checked here):
`packages/py-common/src/galaxy_common/policy.py` (fail-closed `authorize`:
deny → 403 + audit, VP error → 503 + audit, no retry),
`packages/py-common/src/galaxy_common/idempotency.py` (effective key
`{handler}#{principal}#{hash(resolved_key)}`, principal from the **verified**
caller contextvar),
`packages/py-common/src/galaxy_common/observability.py`
(`resolve_correlation_id`: ≤ 64 chars, `[A-Za-z0-9._-]` only, mismatch
discarded + fresh id generated, never echoed),
`packages/py-common/src/galaxy_common/events.py` (`assert_no_secrets` before
every outbox row, fail-closed),
`infra/lib/event-hub-stack.ts:616-645` (the demo-consumer queue policy this
change copies: `sqs:SendMessage` from `events.amazonaws.com` with
`aws:SourceAccount` + `aws:SecureTransport`, plus an explicit non-TLS Deny —
AwsSolutions-SQS4).

Board: findings TM-SO-01 and TM-SO-02 posted as red-flags addressed to
`technical-designer`; the design's flagged async trust note (HLD Security /
LLD §9) is answered here as accepted risk AR-1 with a forward obligation
(board decision posted).

## 1. Assets and data classification

| Asset | Classification | Where it lives | Notes |
|---|---|---|---|
| Service orders + items (`service_order`, `service_order_item`) | Business-confidential (enterprise customer references via `relatedParty`; site ids; mapped characteristics); **no PII, no natural-person data in the walking skeleton** | DSQL (shared cluster); full TMF resource as opaque `order_payload` jsonb (never filtered on); items in typed columns + `characteristics` jsonb | Integrity-critical: change 6 orchestrates from these; the state machine is the invariant; no TTL anywhere (the 12-month rule is structural, D8) |
| `decomposition_run` (`UNIQUE(product_order_id)`) | **Integrity-critical access-control data** — the cross-entry, cross-principal idempotency guard + the durable failure report | DSQL; `failure_report` jsonb (reasonCode/reason/item), `rule_versions_used` jsonb, correlation id | Tampering or absence = duplicate service orders or a lost failure report; written only inside the committed transaction (D5/D6) |
| Cancellation + revision traceability (`service_order_cancellation`, `service_order_revision`) | Business-confidential; PONR facts (`ponr_report`, `past_ponr`, `ponr_details`) are **integrity-critical control data** | DSQL; PONR facts per item, monotonic `true`-only (m-0333) | A forged `pastPONR=true` blocks cancellation/revision (T-19); a forged un-report is impossible by construction (monotonic) |
| Outbox rows (`service_ordering_outbox`) | Publisher-owned operational data | DSQL; py-common `OUTBOX_DDL` shape renamed per m-0027 | Sweeper reads via the `GALAXY_OUTBOX_TABLES` registry (regex-validated, delivered); `assert_no_secrets` before every row |
| M2M client secret (`galaxy/dev/service-ordering/m2m-client-secret`) | Secret | **Secrets Manager only** (written by the ComponentIdentities provisioner, ADR-0003/0004; never CFN state/outputs/logs) | Read at run time by `m2m.py` from **both** the API and the consumer function; IAM `GetSecretValue` scoped to the secret path; one client, three audiences (hub publish + product-ordering reads + service-catalog reads/evaluation, ADR-0010) |
| M2M access tokens (hub publish, order/catalog reads) | Bearer credentials | In-memory per warm environment, 55-min cache | Never stored, never logged, never returned |
| `manageServiceOrder` Cedar action + policies (`serviceOrderingCommand`, `serviceOrderingRegisterHub`, `serviceOrderingPublishBinding`) | Security configuration | Existing `GalaxyIdentity` policy store; additive `CfnPolicy` ×3 with deploy-time client-id tokens interpolated by CDK | Default-deny store; cross-kind confusion default-denied; the command policy names exactly one Client principal (the service-ordering M2M client) |
| Platform idempotency records / event dedupe claims | Operational | DynamoDB `galaxy-idempotency` (shared) / `galaxy-event-dedupe` (shared) | Principal-scoped effective keys (ICA TM-01 binding inherited); consumer claim `service-ordering#<eventId>` with 7-day TTL |
| Events (5 produced; create event carries the **full** service-order resource; 4 consumed) | Business-confidential | Envelope → hub boundary → bus → listener queues | `assert_no_secrets` publisher-side + hub-boundary re-check (delivered); payload = TMF resource shape only; `orderid` = product order id, `subject` = service order id (DecompositionFailedEvent: product order id, m-0326) |
| SQS delivery queue + DLQ (`galaxy-eventhub-service-ordering[-dlq]`) | Operational; **IAM-only channel** (no caller token on messages) | `maxReceiveCount` 5; queue policy: `SendMessage` from EventBridge (this account) over TLS only + explicit non-TLS Deny | The bus registration is the async entry's authorization boundary — see AR-1 |

No durable executions in this change, so "secrets in step results" is N/A;
secrets in logs are covered by Powertools redaction + `assert_no_secrets`
(outbox path, re-checked at the hub boundary) + the provisioner's delivered
`secrets_guard`.

## 2. Trust boundaries and entry points

| Boundary / entry point | Exposure | Controls |
|---|---|---|
| Internet → `galaxy-dev-service-ordering` HTTP API (`/tmf-api/serviceOrderingManagement/v5`) | Public | **Handler-side** JWT auth (`tmf_handler(auth=AuthConfig(...))`, required-by-default — ICA TM-02 closure inherited); audience = PKCE web client + the service-ordering M2M client id; stage throttle 100 rps / 50 burst; TMF-shaped 401/403/503 |
| Caller → command routes (decomposition, cancel-create, hold/unhold, status report, PATCH) | Public | Fail-closed Cedar `manageServiceOrder` per command (the service-ordering M2M client pinned by client id; admin via the delivered blanket permit); deny → 403 + audit; VP unavailable → 503 + audit; `Idempotency-Key` required on decomposition/report/cancel |
| Caller → read routes (list/get, `getDecomposition`, `getCancelServiceOrder`) | Public | Auth-only by design (D13 — no scoping dimension exists yet; same posture as catalog D8 and product-ordering D12) — see AR-2 |
| Bus rule → SQS delivery queue → consumer Lambda | AWS-internal, **IAM-only** | Queue policy: `SendMessage` from `events.amazonaws.com` with `aws:SourceAccount` + TLS only + explicit non-TLS Deny (the delivered demo-consumer pattern, verified `infra/lib/event-hub-stack.ts:616-645`); messages carry no caller token → the **hub registration (`component=product-ordering`) is the authorization boundary** for the async entry — see AR-1 |
| Consumer Lambda → DSQL / product-ordering API / service-catalog API / hub publish boundary / Secrets Manager / token endpoint | AWS-internal | Same `decomposition.py` module as the sync entry: order/catalog reads with the dedicated M2M token (ADR-0010), post-commit hub publish, `assert_no_secrets` on outbox rows; least-privilege IAM per function (design §8 — consumer carries scoped `GetSecretValue`, dedupe-table Get/Put/Delete, SQS Receive/Delete on the delivery queue + DLQ only; no VP, no JWT vars) |
| API Lambda → DSQL / VP / Cognito JWKS / Secrets Manager / token endpoint / idempotency table | AWS-internal | Least-privilege IAM per function (design §8: DSQL connect, `IsAuthorized` on the policy-store ARN, `GetSecretValue` scoped to the secret path, all five idempotency verbs — the m-0015 lesson; no SQS); `cdk-nag` clean; `GALAXY_POLICY_FORCE_FAIL` never set by the stack |
| Lambda → product-ordering / service-catalog REST (ADR-0010) | AWS-internal | Fixed base URLs from stack config (`GALAXY_PRODUCT_ORDERING_API_URL`, `GALAXY_SERVICE_CATALOG_API_URL`) — **no caller-supplied URL is ever fetched**; own M2M token (auth-only reads/evaluation on both targets); connect 2 s / read 5 s, no in-path retries; 5xx/timeout/own-token-error → 503, nothing stored |
| Lambda → hub publish boundary | AWS-internal | Dedicated M2M client pinned by `name/serviceOrderingPublishBinding` to `sourceComponent == "service-ordering"` (ADR-0003); publish failure absorbed post-commit, sweeper recovers |
| Hub sweeper → `service_ordering_outbox` | AWS-internal (scheduled) | Delivered sweeper; table name regex-validated before interpolation; registry entry added additively |
| Custom resources (migrations; deploy-time hub registration) | CFN-invoked | Migrations: idempotent via the `schema_migrations` ledger; IAM: DSQL connect only. Hub registration: the component M2M token (granted `registerHub` by an additive Cedar policy); ensure-idempotent (201 / 409 AlreadyRegistered → success); the hub verifies the queue's dead-letter policy and never mutates a queue it does not own |
| Future: service-ordering agent / MCP tools via AgentCore Gateway | — (seam only) | The OpenAPI contract doubles as the tool surface; agent writes must go through the same Cedar-gated API, never direct DB access (AGENTS.md §2.5) — forward obligation recorded (T-13) |

Not applicable to this change: inbound callback/webhook endpoints (**none** —
status reports are synchronous REST commands, D9; no callback-correlation
table exists, design §2; no HMAC/OAuth callback surface); outbound calls to
caller-supplied URLs (**no SSRF surface** — the only outbound calls are the
fixed product-ordering, service-catalog and hub URLs from stack config);
agents/MCP tools and prompt injection (none — seam noted); UIs and
`localStorage` (no frontend); durable executions (none); JSONata/templating
(no JSONata in this change; rule evaluation is the delivered catalog endpoint's
concern).

## 3. STRIDE table

| # | Threat | Element | S/T/R/I/D/E | Likelihood / Impact | Required mitigation | Design covers? |
|---|---|---|---|---|---|---|
| T-1 | Forged/tampered token accepted on the HTTP API | `galaxy_common.auth` (reused) | S | Low / High | RS256 pinning, `iss`, `exp`/`nbf`/`iat`, `token_use=access`, audience via `aud`-or-`client_id`, deterministic principal-kind rule (`sub == client_id` ⇒ Client) — all closed in ICA TM-01 and inherited as-is (verified in `auth.py`, archived TM-PO re-verification) | Yes (delivered helper) |
| T-2 | Wrong principal kind on a command route (user token as Client, or M2M token as User) | Cedar policies + `galaxy_common.auth` | E | Low / Medium | `serviceOrderingCommand` names exactly one Client principal (the service-ordering M2M client id); the delivered `adminFullAccess` requires `principal is User`; kind rule is deterministic; cross-kind confusion default-denied (design §9) | Yes (D13; policy text §5) — build-verify with real Cedar (m-0015 lesson) |
| T-3 | M2M client publishes events impersonating another component (`source: urn:galaxy:<other>`) | Hub boundary + Cedar | S | Low / High | ADR-0003/0004 dedicated client pinned by `name/serviceOrderingPublishBinding` to `sourceComponent == "service-ordering"`; the hub boundary validates the binding (delivered); client id joins the hub audience automatically via ComponentIdentities | Yes (D12/ADR-0004) — build-verify with real Cedar |
| T-4 | Anonymous endpoint via forgotten auth wiring | `tmf_handler` wiring | E | Low / High | Auth required-by-default at handler construction (ICA TM-02 closure, delivered); all 10 routes use `auth=AuthConfig(...)` (design §5 route table); the router answers unknown routes with TMF 404 | Yes (inherited; design §5) |
| T-5 | **Mass assignment via merge-patch** — `state`, `id`, `relatedEntity`, `serviceOrderItem` or unknown keys applied | PATCH handler + contract | T | Low / Medium | Closed patchable allowlist `{description, category, priority, requestedStartDate, requestedCompletionDate, relatedParty}`; `state` is **never** patchable (hold/unhold are dedicated actions); any other key → 400 naming the key, in **every** state; `null` values rejected; state-guard: patch accepted only in `acknowledged`/`inProgress` (else 409); `additionalProperties: false` on the contract makes Schemathesis exercise it | Yes (§1; contract `ServiceOrderUpdate` closed) |
| T-6 | Mass assignment via creation payloads (`state`, `id`, `href` injected) | Decomposition/cancel/report handlers + contract | T | Low / Medium | **No direct create exists** — decomposition is the single creation path (m-0332) and service orders always start `acknowledged` by construction; the decomposition command is closed against `{productOrderId}`; `CancelServiceOrderCreate` is closed against `{serviceOrder, cancellationReason, requestedCancellationDate, completionMessage}` + optional `@type`; `FulfillmentStatusReport` is closed against `{signal, items}` with `items[]` closed against `{itemId, pastPONR, reportedBy, details}`; any other key → 400 naming the key | Yes (§1; contract closed) |
| T-7 | SQL injection via `state`/`productOrderId` filters, `fields=`, paging params, or `{id}` path | `repository.py` | T | Low / High | Parameterized SQL only (AGENTS.md §8.4); `fields=` is an allow-list applied as a post-query projection (unknown attribute → 400), never interpolated into SQL text; `state` filter is a typed enum column; `limit` bounded ≤ 1000, `offset` ≥ 0; `{id}` path params are UUIDs server-side (cross-component ids are text columns, parameterized) | Yes (design › Security; §2) — build-verify that `fields=` never reaches SQL text |
| T-8 | SSRF via any caller-supplied URL | Outbound path | S | Low / High | **No caller-supplied URL is ever fetched**: the only outbound calls are the fixed product-ordering, service-catalog and hub URLs from stack config; JWKS/VP/Secrets/token endpoints are fixed config, never request-derived. Residual: the `productOrderId` **path segment** interpolated into the order-read URL is caller-supplied text — see TM-SO-02 (minor hardening) | Partial (TM-SO-02) |
| T-9 | Secrets riding an event or an outbox row | `OutboxWriter`, `HubPublisher`, hub boundary | I | Low / High | `assert_no_secrets` runs before every outbox row is written (py-common, fail-closed — verified) **and is re-run at the hub boundary** (delivered); rejection never echoes the value; Powertools redaction on logs. Event bodies carry the TMF resource shape only (order ids, states, reason codes — no credentials by construction) | Yes (design › Security; delivered) |
| T-10 | M2M secret leaks via CFN state, logs, outputs or responses | ComponentIdentities provisioner (delivered), `m2m.py` | I/D | Low / High | Delivered asset reused: secret written straight to Secrets Manager, only the client id returned to CFN; `secrets_guard` on the provisioner's log/response paths; `m2m.py` caches the **token** (never the secret), never logs/returns it; stack outputs are `ApiEndpoint` + queue URL/ARN only; `GetSecretValue` scoped to the secret path on both functions | Yes (delivered asset; design §7/§8) |
| T-11 | Policy-service outage converts to allow | `galaxy_common.policy` (reused) | R | Low / High | Fail closed: one VP call, no retry; timeout/error → 503 `PolicyServiceUnavailable` + `failed` audit; deny → 403 + `denied` audit; audit-write failure propagates as a contained 500 — the request stays denied (ICA TM-05 closure; verified in `policy.py`) | Yes (verified in code) |
| T-12 | Cross-tenant idempotency replay (caller B replays caller A's key) | `IdempotencyGateway` (reused) | S/R | Low / Medium | Effective key `{handler}#{principal}#{hash(resolved_key)}` with the principal from **verified** claims (contextvar set inside `tmf_handler`; verified in `idempotency.py`); failed commands do not consume their key — the spec's 503-then-retry scenario holds; the async entry skips the gateway (no caller principal) and relies on the `UNIQUE(product_order_id)` guard, which is cross-principal by construction | Yes (verified in code; D5) |
| T-13 | Prompt injection / agent tool overreach via the future MCP seam | Seam (no agents in this change) | S | N/A now | No agents/MCP tools in this change. Forward obligation: the contract doubles as the future service-ordering agent's tool surface; order payloads, event payloads and failure-report text (caller/catalog-supplied) must be treated as **untrusted tool output**; agent writes go through the same Cedar-gated API, never direct DB access (AGENTS.md §2.5) | Yes (seam recorded; forward obligation) |
| T-14 | Event forgery / double-publish / lost event | Outbox + sweeper + hub | T/D | Low / Medium | Events reach the bus only through the hub boundary with the bound M2M client; outbox row written in the same transaction as the state change; publication is at-least-once with consumer dedupe on `data.eventId` (== envelope `id` == row id); conditional `UPDATE … WHERE published_at IS NULL` makes publisher/sweeper races effect-free; rejected transitions write nothing (409 path); the immediate-cancel transaction writes three outbox rows in one transaction — exactly one event per effect | Yes (D12/§7; delivered hub) |
| T-15 | Duplicate decomposition (sync retry, async redelivery, concurrent both entries) | Decomposition handler + DSQL | D/T | Medium / Medium | Two-layer guard (D5): principal-scoped `Idempotency-Key` gateway (sync) + `decomposition_run UNIQUE(product_order_id)` (cross-entry, cross-principal); unique violation → rollback, load the original run, return the original result; failed commands do not consume their key; OCC exhaustion → 503, never a silent double-write; transient failures store **nothing** (no run row) so the retry produces exactly one set | Yes (D5/D6/§3.4/§2) |
| T-16 | State-machine bypass (transition from a final state, report while held, patch outside allowed states, hold from a non-`inProgress` state) | Domain layer | T | Low / Medium | One `ALLOWED_TRANSITIONS` map over the full 11-state set; every mutation goes through it; disallowed → 409, state unchanged, **no event**; the service order is re-loaded inside the transaction and re-validated against the fresh state on OCC retry, so a lost race becomes a clean 409, never a double event; no signal lists `held` (held orders reject state-changing reports); no aging/TTL/expiry anywhere (D8) | Yes (D8/§3.1/§3.2/§2) |
| T-17 | **Async channel abuse** — a principal that can get a message onto the delivery queue (or onto the bus) triggers decomposition/cancellation of any product order without a caller token or Cedar check | SQS delivery queue + consumer | S/E | Low / Medium | The queue policy is the control: `SendMessage` from EventBridge **in this account** over TLS only (verified pattern); the bus itself accepts publishes only from bound component M2M clients (each pinned to its own `sourceComponent`), so only product-ordering can emit the consumed event types; messages carry no caller token → the consumer runs no JWT/Cedar step. **Accepted for the showcase with a forward obligation** (AR-1) | Yes (design §9 trust note) — evaluated and accepted here |
| T-18 | Dependency outage / misconfiguration converts to silent acceptance or data loss | Order/catalog clients (§4) | R/D | Low / High | Evaluation runs **before any write** (all-or-nothing, D6); unreachable/5xx/timeout/**own-token errors (401/403)** → 503 `DependencyUnavailable`, nothing stored, key not consumed; dependency 404 → 404/400 (the referenced resource does not exist), not an outage; no in-path retries (layered retry ownership); negative results never cached; 60 s TTL cache only for immutable active specs | Yes (D4/D6/§4) |
| T-19 | PONR-fact abuse — a caller reports `pastPONR: true` on items to block legitimate cancellation/revision, or a revision/cancellation races the PONR report | Status-report handler + domain | T/E | Low / Medium | `manageServiceOrder` gates every report (only the M2M client and admins can report — the PONR reporter is a trusted machine identity, change 6's coordinator); facts are **monotonic `true`-only** (an item once reported past PONR is never un-reported — a forged un-report is impossible by construction); `itemId` must belong to the service order (else 400); a fact never moves a state to `cancelled` by itself; the acting correlation id is recorded (`ponr_details.reportedBy/reportedAt`) | Yes (D9/§3.2; m-0333) |
| T-20 | **Stale-event decomposition of a cancelled/terminal order** — a delayed or redelivered `ProductOrderCreateEvent` (or a cancellation racing the decomposition commit) creates service orders for an order that is no longer active | Decomposition handler (§3.4) | T/I | Low / Medium | The design's stated mitigation (D3: "the handler reads current state") is only half-implemented: §3.4 reads the order but **never branches on its state**. Fix: specify the behavior when the read order is in a cancellation/final state — permanent no-op (async: log + ack; sync: 409/400) or a committed failed run; the design must choose one | **No — TM-SO-01 (minor)** |
| T-21 | DoS / flood (unauthenticated traffic, oversized payloads, deep paging, queue flood) | HTTP API + queue | D | Low / Low | Stage throttle 100 rps / 50 burst; `limit` ≤ 1000 / `offset` ≥ 0; evaluation request bounded by the catalog's own contract limits (≤ 100 characteristics, ≤ 100 sites, ≤ 64 KB — service-ordering enforces the same bounds before calling, design › Security); `items[]` ≤ 100; hub boundary bounds the envelope (≤ 250 KB, delivered); queue batch 10 + DLQ caps redelivery; showcase volumes (≤ 1,000 orders, ≤ 100 events/day) | Yes (design NFRs; recorded) |
| T-22 | Unbounded `X-Correlation-Id` / `Idempotency-Key` bloats logs and events | Request boundary | D | Low / Low | `resolve_correlation_id` bounds the id (≤ 64 chars, `[A-Za-z0-9._-]` only) and **substitutes** a fresh id on mismatch — never echoed, never logged raw (verified in `observability.py`); the idempotency gateway hashes the key (no bound needed); the contract deliberately declares no `maxLength` (m-0139 lesson) because the delivered helper substitutes; the async entry seeds the correlation id from the event's `correlationid` extension (hub-validated envelope) | Yes (verified in code) |
| T-23 | Role revocation/demotion not effective until token expiry | `cognito:groups` claim | E | Medium / Medium | Bounded by the 60-min access-token lifetime (ICA TM-03 closure inherited) | Yes (inherited, recorded) |
| T-24 | Orphaned M2M client + secret after teardown | Cognito client, Secrets Manager | I | Low / Low | Provisioner Delete is a no-op by design (ADR-0004); the teardown runbook removes client + secret explicitly (design › Migration Plan step 8) | Yes (recorded) |
| T-25 | Real-IAM gaps invisible to moto-based contract tests | Deploy smoke | — | Medium / Medium | Board m-0015 lesson: the design mandates ≥1 **real-AWS** command check before "done" (smoke list, design §8); the consumer's grant list is consistent with the shared module's needs (scoped `GetSecretValue`, dedupe verbs, SQS Receive/Delete — no TM-PO-01 repeat); the integration suite exercises the M2M command grant, the admin blanket permit and a non-authorized caller's 403 | Yes (design §8/§12) |
| T-26 | Revision-diff poisoning — a crafted revision (new ProductOrder with a `supplements` reference) rewrites in-flight items | Revision path (§3.4 step 7) | T | Low / Medium | Revisions are created only through product-ordering's `manageProductOrder`-gated API (delivered); the revision path re-evaluates through the catalog's deterministic seam (no caller-supplied decomposition results are accepted — the diff is computed, not trusted); items past PONR are never modified (monotonic facts); every update is stamped with the revision id and recorded in `service_order_revision` (traceability); the diff match key (source item + spec + site) prevents cross-item confusion | Yes (D10/§3.4/§2) |

## 4. Galaxy-specific checks

- **SSRF via registry URLs:** N/A and pass — the component makes **no outbound
  calls to caller-supplied URLs**. The only outbound HTTP is the fixed
  product-ordering URL (`GALAXY_PRODUCT_ORDERING_API_URL`), the fixed
  service-catalog URL (`GALAXY_SERVICE_CATALOG_API_URL`) and the fixed hub
  publish URL (`GALAXY_HUB_PUBLISH_URL`) from stack config, plus JWKS/VP/
  Secrets Manager/token-endpoint calls that are all fixed config. No registry
  URLs exist in this change (integration-hub onboarding is change 7). One
  residual hardening item: the `productOrderId` **path segment** interpolated
  into the order-read URL is caller-supplied text with no format validation —
  TM-SO-02 (minor; same class as the delivered TM-SC-3).
- **Callback spoofing:** N/A — **no inbound callback endpoints** in this change
  (status reports are synchronous REST commands with JWT + Cedar, D9; no
  callback-correlation table exists, design §2). The only inbound machine
  credential is the M2M token at the hub boundary (delivered, bound per
  ADR-0003). Pass.
- **IDOR:** covered by accepted risk AR-2 — reads are auth-only (D13, spec:
  "Reading service orders requires a valid access token"); any valid pool
  token, including a customer PM's, reads any service order including its
  enterprise customer references. No customer/PM scoping dimension exists yet
  (same posture as catalog D8 and product-ordering D12); the `authorize()`
  seam already carries `targetCustomer`/`assignedCustomers` context for change
  9's portal scoping. Pass with the recorded scope.
- **Prompt injection / agent tool overreach:** N/A — no agents or MCP tools in
  this change. Seam recorded (T-13): the contract is kept strictly
  TMF641/TMF630-conformant (Galaxy extensions clearly marked) so it doubles as
  the future AgentCore Gateway tool schema; when the service-ordering agent
  lands, order payloads, event payloads and failure-report text are untrusted
  tool output, and its writes must traverse the same Cedar-gated API.
- **Secrets in step results, logs or events:** no durable steps in this change.
  Events: `assert_no_secrets` runs publisher-side before every outbox row
  **and is re-run at the hub boundary** (delivered rule 6) — a direct
  `POST /publish` caller cannot bypass it; rejection never echoes the value.
  Logs: Powertools redaction inherited; the provisioner's `secrets_guard`
  covers the custom-resource paths (delivered, tested). The M2M secret is read
  at run time by both functions (scoped `GetSecretValue`), cached as a token
  (never the secret), and never logged, cached or returned. Note:
  `ServiceOrderCreateEvent` carries the **full** created service-order
  resource (business-confidential customer references) — accepted
  classification (AR-6), TMF resource shape only, no secrets by rule. Pass.
- **Mass assignment in TMF PATCH:** closed — explicit patchable allowlist
  `{description, category, priority, requestedStartDate,
  requestedCompletionDate, relatedParty}`; `state` is never patchable
  (hold/unhold are dedicated actions); any other key → 400 naming the key, in
  every state; `null` rejected; state-guard restricts patching to
  `acknowledged`/`inProgress`; `additionalProperties: false` on the contract.
  There is no direct-create payload at all (decomposition is the single
  creation path); the cancel and status-report payloads are closed the same
  way. Pass.
- **DLQ replay safety (idempotency):** covered — publication is
  at-least-once by design; consumers dedupe on `data.eventId` (claim
  `service-ordering#<eventId>`, 7-day TTL, released on transient failure so a
  post-fix redrive reprocesses); the decomposition guard is
  `UNIQUE(product_order_id)` — a **cross-time** guard that holds even after
  the 7-day dedupe TTL expires (a redrive re-runs the handler and resolves to
  the original run); cancellation propagation is naturally idempotent (a
  redelivered event finds terminal states and transitions nothing); the
  sweeper's conditional `published_at` update makes publisher/sweeper races
  effect-free. One bounded residual recorded (not a finding): a Lambda crash
  **between** the dedupe claim and the commit leaves the claim in place while
  the message redelivers → the redelivery is skipped and the trigger is lost
  until a sync re-trigger (the fallout path); the window is small and the sync
  entry recovers it by construction. Pass.
- **Fail-closed authz (verified in code):** `packages/py-common/.../policy.py`
  — deny → 403 + `denied` audit; VP timeout/error → 503 + `failed` audit, no
  retry; an audit-write failure propagates as a contained 500 and the request
  stays denied. The stack never sets `GALAXY_POLICY_FORCE_FAIL` (design §8/§10).
  Holds.
- **Least-privilege IAM:** per-function grants (design §8): API function —
  DSQL connect, `IsAuthorized` on the policy-store ARN, `GetSecretValue` scoped
  to the secret path, five idempotency verbs, no SQS; consumer — SQS
  Receive/Delete on the delivery queue + DLQ only, `GetSecretValue` scoped to
  the secret path (same scope as the API function, rationale stated — the
  shared decomposition module reads the secret on the queue path too, the
  TM-PO-01 lesson applied up front), dedupe-table Get/Put/Delete, no VP, no
  JWT verification; migration — DSQL connect only; hub-registration — the M2M
  secret read only. The delivery queue policy allows `sqs:SendMessage` from
  EventBridge (this account) over TLS only, with an explicit non-TLS Deny
  (AwsSolutions-SQS4). `cdk-nag` clean is a build-stage verification item.

## 5. Findings (all minor, owner `technical-designer`; resolve in the build or flag as build requirements)

- **TM-SO-01 Decomposition of a cancelled/terminal product order is
  unspecified (design.md §3.4 vs HLD Risks).** The HLD's stale-event mitigation
  claims "a cancellation that lands between the event and the read makes the
  handler see the current state and act on it" (design.md › Risks), but
  §3.4's algorithm reads the order (step 2) and branches only on the
  `supplements` reference (step 3) — it **never inspects the order's state**.
  Consequences: (a) a delayed or redelivered `ProductOrderCreateEvent` arriving
  after the order was cancelled decomposes a cancelled order into service
  orders; (b) a cancellation event processed *before* the decomposition
  transaction commits finds no service orders to propagate to, and the commit
  then creates an `acknowledged` service order for an already-cancelled
  product order. Impact is bounded (the service order is visible and can be
  cancelled via the cancel command; no data corruption; the spec does not cover
  this case), but the design's own stated guarantee is not backed by the
  algorithm. **Fix guidance:** add a state check to §3.4 step 2/3 — when the
  read order is in a cancellation or final state (`pendingCancellation`,
  `cancelled`, `rejected`, `completed`), decomposition is a permanent no-op:
  async entry → log + ack (no run row — a redelivery re-reads and no-ops; the
  sync entry exists for legitimate re-triggers); sync entry → 409 `StateConflict`
  (or 400) naming the order state. State the choice explicitly so the
  classification tests (§3.6) cover it. Board: red-flag posted to
  `technical-designer`.
- **TM-SO-02 `productOrderId` is not format-validated before URL interpolation
  and storage (contracts/openapi/service-ordering.yaml `ProductOrderIdPath`,
  `DecompositionCommand.productOrderId`, `ProductOrderFilter`; design.md §3.4
  step 2).** The contract declares these as `type: string, minLength: 1` with
  no format, and the async path takes `detail.orderid` from the event; the
  handler interpolates the value into
  `GET {GALAXY_PRODUCT_ORDERING_API_URL}/productOrder/{id}` and stores it in
  `decomposition_run.product_order_id` (text). A value containing `/`, `..` or
  other path-significant characters could reach a different product-ordering
  route with the M2M token (reads are auth-only; commands are Cedar-gated and
  the service-ordering client holds no `manageProductOrder`, so impact is
  limited — but the M2M token is accepted on every product-ordering route, and
  intermediary normalization behavior is implementation-dependent). Same class
  as the delivered TM-SC-3 (service-catalog). **Fix guidance:** validate
  `productOrderId` as a UUID (product-ordering ids are server-assigned UUIDs)
  — or at minimum reject anything outside `[A-Za-z0-9._-]{1,64}` — at every
  boundary (sync body, path parameter, collection filter, async `orderid`
  extension) with a TMF 400 naming the field, and percent-encode the segment
  when building the outbound URL. Add a unit test for the traversal-shaped
  values. Board: red-flag posted to `technical-designer`.

### Observations (recorded, no action)

- **Dedupe-claim crash window** (see DLQ replay safety above): a crash between
  the claim `PutItem` and the commit leaves the claim in place; the redelivery
  is skipped and the trigger is lost until a sync re-trigger. Bounded,
  recoverable by construction; the demo-consumer pattern is delivered and
  tested as-is.
- **`registerHub` grant persists at run time** (not deploy-time only): the
  component M2M client holds `registerHub` permanently, not just during the
  deploy-time registration. The same client already holds the publish binding
  and the command grant, so a secret compromise is already game-over on those
  paths; the hub verifies the target queue's dead-letter policy and never
  mutates queues it does not own (delivered). Inherited posture, recorded.
- **`order_payload`/`characteristics`/`ponr_details` jsonb columns are opaque
  and never filtered on** (DSQL rule) — no injection or index-abuse surface
  there; they are written from validated Pydantic models only.

### Accepted risks (recorded, no action)

- **AR-1 — the async channel's authorization boundary is the bus registration
  (the trust note flagged in HLD Security / LLD §9), evaluated and accepted.**
  The delivery queue accepts `SendMessage` only from EventBridge **in this
  account** over TLS (the delivered demo-consumer pattern, verified in
  `infra/lib/event-hub-stack.ts:616-645`); messages carry no caller token, so
  the consumer runs no JWT/Cedar step. Assessment: the effective sender set is
  {the hub's bus rule delivering `component=product-ordering` events} ∪
  {any EventBridge rule an account principal can create} — and the bus itself
  accepts publishes only from bound component M2M clients (each pinned to its
  own `sourceComponent`), so only product-ordering can emit the consumed event
  types. A forger would need account-level deploy privileges (`events:PutRule`
  or bus publish), which already permit far worse actions in this account;
  within the showcase's threat model (no external principals, single account,
  no VPC), the queue policy + the hub registration are the controls. This is
  **broader than product-ordering's AR-1** (whose sender was a single known
  simulator role): here any in-account EventBridge rule can target the queue.
  **Accepted for the showcase; the queue policy is the control.** *Forward
  obligation:* when change 6 (orchestration) or change 7 (integration hub)
  widens who can publish product-ordering events or create bus rules — or when
  any external principal gains account credentials — the async channel must
  carry caller identity (or the queue policy must pin the specific rule ARN)
  before a new principal can act through it. Board: decision posted.
- **AR-2 — reads are auth-only (D13):** any valid pool token — including a
  customer PM's — reads any service order, including enterprise customer
  references (`relatedParty`) and the full decomposition run record. Spec'd
  behavior ("Reading service orders requires a valid access token") and the
  same posture as catalog D8 and product-ordering D12; no scoping dimension
  exists yet. The `authorize()` seam already carries
  `targetCustomer`/`assignedCustomers` context, so change 9's portal scoping is
  a policy addition, not a redesign. Revisit when the Project Portal lands.
- **AR-3 — DSQL `admin` role (ICA-12):** every function connects as `admin`;
  DB-level least privilege is not available in the delivered cluster pattern —
  inherited platform posture.
- **AR-4 — M2M secret rotation:** none (ICA TM-06 inheritance); teardown
  runbook removes client + secret explicitly (design › Migration Plan step 8).
- **AR-5 — token revocation / role-removal window ≤ 60 min** (inherited
  platform posture, ICA TM-03).
- **AR-6 — `ServiceOrderCreateEvent` carries the full created service-order
  resource** (business-confidential customer references) to every registered
  listener's queue. Accepted: the payload is the TMF resource shape only (no
  secrets by rule; `assert_no_secrets` on both sides), and listeners are
  hub-registered internal components. Same posture as product-ordering AR-6.
- **AR-7 — no audit of successful mutations** (inherited posture): deny/failed
  are audited; successful changes are traceable via the event stream,
  `updatedAt`, `last_applied_revision_id`, `ponr_details.reportedBy/reportedAt`
  and correlation-id logs. A per-mutation audit table is a later hardening
  item.
- **Pattern-based redaction** inherited from py-common is not exhaustive.
- **Event-hub fixes pending redeploy** (m-0082/m-0334 lineage): the demo's
  "listener receives the event" leg depends on the `Galaxy-dev-EventHub`
  redeploy and on registering listeners with `component=` queries; this
  change's own legs (outbox row written in the same transaction, publish
  attempted, run recorded) are provable regardless. Not a security defect —
  recorded for sequencing.

## 6. Verdict

**PASS** (no blocker/major). Two minor hardening findings (TM-SO-01, TM-SO-02)
routed to `technical-designer` via board red-flags; neither changes the
architecture, and both are resolvable in the build or as flagged build
requirements. The design's flagged async trust note (HLD Security / LLD §9) is
evaluated and **accepted as AR-1 with a forward obligation** (board decision
posted).

Everything else AGENTS.md §8.6 requires for this change is present and verified:
authn on every route (T-1/T-4); fail-closed Cedar authz on every command,
verified in `policy.py` (T-2/T-11); no SSRF surface beyond the recorded
path-segment hardening item (T-8/TM-SO-02); no callback surface (N/A); mass
assignment closed on PATCH and on every command payload, with no direct-create
path at all (T-5/T-6); secrets confined to Secrets Manager with
`assert_no_secrets` on both event sides (T-9/T-10); parameterized SQL only
(T-7); two-layer idempotency with the cross-entry, cross-principal
`UNIQUE(product_order_id)` guard, complete on both entries (T-12/T-15); state
machine enforced in the domain layer with in-transaction re-validation (T-16);
PONR facts monotonic and Cedar-gated (T-19); the flagged async trust note
evaluated and accepted (T-17/AR-1). Build-stage verification items for code
review: real-Cedar checks (service-ordering client accepted; non-authorized
caller 403; publisher claiming another source component rejected at the hub
boundary), `cdk-nag` clean on the new stack, the consumer's grants exercised
by the async smoke legs on real AWS (m-0015 lesson), the TM-SO-01 state check
and the TM-SO-02 id-validation tests, and a redaction test for the M2M bearer
token in client exceptions.

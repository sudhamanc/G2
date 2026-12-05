# Threat model: add-event-hub

Mode: `threat-model` (post-LLD). Inputs: `proposal.md`, `design.md` (HLD + LLD, D1–D9),
`specs/event-hub/spec.md`, `contracts/openapi/event-hub.yaml`,
`contracts/asyncapi/event-hub.yaml`, AGENTS.md §2.4/§7/§8.6 (binding). Reference pattern:
the delivered identity-access threat model (archive `2026-12-04-add-identity-access`);
its TM-01…TM-08 closures (RS256 pinning, `token_use`, deterministic principal-kind rule,
required-by-default auth, principal-scoped idempotency) are inherited by the hub because
the hub reuses `galaxy_common.auth` / `tmf_handler` / the idempotency helper as-is.

## 1. Assets and data classification

| Asset | Classification | Where it lives | Notes |
|---|---|---|---|
| Event payloads (`data.event` bodies) | Order/customer-adjacent business data; **no PII, no secrets by rule** | Envelope → bus → per-consumer queues → DLQs | Guarded publisher-side by `assert_no_secrets` (py-common); hub boundary does **not** re-check (TM-03) |
| M2M client secret | Secret | Secrets Manager only (`galaxy/dev/identity/m2m-client-secret`, delivered) | Read by demo publisher via `GetSecretValue`; no new secrets in this change |
| Access/refresh tokens | Bearer credentials | Client-side; short-lived (60 min) | Inherited from identity-access; no revocation until expiry |
| Hub registrations (`event_subscription`) | Integrity-critical routing data | DSQL | `query` determines what a consumer receives; tampering = event redirection/suppression |
| Redrive audit (`event_redrive_audit`) | Security evidence | DSQL (append-only by convention) | Operator identity, time, message id, outcome |
| Dedupe state (`galaxy-event-dedupe`) | Integrity-critical (consumer-side) | DynamoDB, TTL 7 d | A cleared/spoofed claim enables double effects or suppresses events |
| Outbox rows | Publisher-owned operational data | DSQL, component-prefixed tables (D9) | Sweeper reads them; table names regex-validated before interpolation |
| Delivery queues / DLQs / bus rules | AWS delivery infrastructure | SQS / EventBridge, provisioned at registration time | Runtime AWS mutation on a user command — the hub's IAM role is a high-value target |
| Cedar policies + `eventOperator` role | Security configuration | Existing Verified Permissions store; Cognito group | Default-deny; additive |
| Platform idempotency records | Operational | DynamoDB (delivered table) | Principal-scoped effective keys (ICA TM-01 binding inherited) |

No durable executions in this change, so "secrets in step results" is N/A; secrets in
logs are covered by Powertools redaction + `assert_no_secrets` (publisher-side).

## 2. Trust boundaries and entry points

| Boundary / entry point | Exposure | Controls |
|---|---|---|
| Publisher (component / demo) → `POST /publish` | M2M client-credentials JWT | Handler-side RS256/JWKS auth + fail-closed Cedar `publishEvent` (Client principals); envelope validation rules 1–5; natural-key idempotency (envelope `id`) |
| Operator (user JWT) → `/hub`, `/hub/{id}`, `/deadLetter*` | Public HTTP API | Handler-side JWT + Cedar (`eventOperator`/admin); `Idempotency-Key` required on register and redrive; TMF-shaped 401/403/503 |
| Hub Lambda → AWS provisioning (`CreateQueue`/`SetQueueAttributes`/`CreateRule`/`DisableRule`/`DeleteQueue`) | AWS-internal | Least-privilege IAM scoped to `galaxy-eventhub-*` queue/rule namespace; ownership tag decides deletion; idempotent provisioning with compensation |
| Bus → consumer queues | AWS-internal | Queue policies restricted to the rule's target role and the consumer's ESM role; no public queue URLs (build-verify, cdk-nag) |
| EventBridge Scheduler → sweeper Lambda | AWS-internal | Own IAM role, no HTTP trigger; **must have no function URL** (build-verify, TM-02) |
| Demo publisher / consumer | Internal Lambdas | No HTTP auth by design — invocation path must not be a public endpoint (TM-02) |
| Handler → Verified Permissions | AWS-internal | Fail closed: timeout/error → 503, never allow (inherited from ICA) |

Not applicable to this change: outbound HTTP to caller-supplied URLs (no SSRF surface —
callbacks pinned to `sqs:<consumerId>`, `https:` rejected with 400); callback/webhook
endpoints (none); agents/MCP tools and prompt injection (none); TMF PATCH (deliberately
absent — registration is immutable, replace = unregister + register).

## 3. STRIDE table

| # | Threat | Element | S/T/R/I/D/E | Likelihood / Impact | Required mitigation | Design covers? |
|---|---|---|---|---|---|---|
| T-1 | Forged/tampered token accepted | `galaxy_common.auth` (reused) | S | Low / High | RS256 pinning, `iss`, `exp`/`nbf`/`iat`, `token_use`, audience — all closed in ICA TM-01 and inherited as-is | Yes (delivered helper) |
| T-2 | User token used on machine endpoint, or M2M token on operator endpoints | Cedar policies | E | Low / Medium | `registerHub` etc. require `principal is User` + `eventOperator`; `publishEvent` permits `Client` only — cross-kind calls denied by default-deny | Yes (D8 policy text; ICA-08 pattern) |
| T-3 | **Any M2M client publishes events impersonating any component** (`source: urn:galaxy:<other>`) | `POST /publish` + Cedar | S | Low / High | Validation checks internal consistency (type↔source component) but **not caller identity ↔ claimed component**; a compromised or buggy client can forge `ProductOrderStateChangeEvent` as product-ordering; publish is log-only (no per-publish audit) | **No** (TM-01) |
| T-4 | Anonymous endpoint via forgotten auth wiring | `tmf_handler` wiring | E | Low / High | Required-by-default auth with construction-time failure (ICA TM-02 closure) — hub handlers all use `auth=AuthConfig(...)` | Yes (inherited) |
| T-5 | **Demo publisher exposed as unauthenticated HTTP** | demo-publisher trigger | E | Medium / Medium | Design says "internal Lambdas (no HTTP auth)" but the handler table lists its trigger as "HTTP (demo script)" — if that is a public function URL, anyone can write `demo_outbox` rows and trigger publishes using the publisher's M2M token (§8.6 violation) | **Contradictory** (TM-02) |
| T-6 | Query-string injection into EventBridge rule patterns / DSQL | registration `query` | T | Low / Medium | Query grammar pinned (5 keys, single exact-match values, URL-encoded); pattern built as a JSON structure from validated values, never string-concatenated; DSQL parameterized; `consumerId` regex-pinned before queue-name interpolation | Yes (grammar + parameterized SQL + regex) — add value-length bounds (TM-05) |
| T-7 | Outbox table-name injection in sweeper | `GALAXY_OUTBOX_TABLES` | T | Low / High | Identifiers cannot be parameterized; names validated against `^[a-z_][a-z0-9_]*$` before interpolation; env var is CDK-maintained, never user input | Yes (D9) |
| T-8 | SSRF via registration `callback` | `POST /hub` | S/T | Low / High | Callback pinned to `sqs:<consumerId>`; `https:` rejected 400; no outbound HTTP fetch anywhere in this change; future HTTP callbacks land behind the integration-hub SSRF guard | Yes (HLD Security; contract) |
| T-9 | Registration floods AWS provisioning (queue/rule quota, cost) | register + IAM role | D/E | Low / Medium | Operator-only (Cedar); one-active-per-consumer (409); EventBridge rule quota bounded; stage throttle recommended (TM-04) | Partial (TM-04) |
| T-10 | Publish flood / oversized envelopes (cost, PutEvents 256 KB limit) | `POST /publish` | D | Low / Medium | M2M-only; stage throttle recommended; envelope size bounds and PutEvents-rejection → 400 mapping not specified | Partial (TM-04, TM-05) |
| T-11 | Poison message redriven in a loop / redrive abuse | redrive API | D/E | Low / Low | Operator-only + audited; each redrive is an explicit authorized action; consumer receive counter restarts by design; idempotent via required `Idempotency-Key` (principal-scoped) | Yes (audit + idempotency) |
| T-12 | Cross-consumer redrive (message sent to the wrong consumer) | redrive matching | T | Low / Medium | Redrive returns the message to the **source queue of the DLQ where it was found**; `MessageId`s unique per message; first-match-wins documented | Yes |
| T-13 | Dedupe `eventId` spoofing / claim clearing (suppress or double-apply events) | `galaxy-event-dedupe` | T | Low / Medium | Keyed `(consumer, eventId)`; claims are conditional writes; a compromised consumer could clear another consumer's claims (shared table, no per-key IAM scoping) — record; 7-day TTL means a redrive after 7 d loses dedupe protection — record | Partial (TM-07) |
| T-14 | Sweeper republish loop on permanently malformed rows | sweeper | D | Low / Low | Row stays unpublished, swept every minute, `PublishFailures` metriced; no max-attempts/quarantine/alarm; `ORDER BY created_at LIMIT 100` can starve newer rows behind ≥100 stuck rows | Partial (TM-06) |
| T-15 | Secrets riding an event | publish boundary | I | Low / High | `assert_no_secrets` runs **publisher-side** (py-common) before store/publish; the hub boundary validation rules 1–5 do **not** re-check, so a direct `POST /publish` caller bypasses the guard | **No** (TM-03) |
| T-16 | Mass assignment in registration | `POST /hub` | T | Low / Medium | No PATCH (immutable registration); `HubCreate` accepts only `callback` (+ optional `query`); `consumerId` derived server-side from the callback; server fields (`state`, `createdAt`, queue names) not settable from input | Yes (contract) |
| T-17 | Unregister deletes the wrong queue / orphaned resources | provisioning retirement | D/T | Low / Medium | Deletion only for queues the hub created (`owner=event-hub` tag); pre-provisioned queues left to their owning stack; `DisableRule` before retire makes every failure mode retry-convergent; `OrphanQueue` metric on best-effort delete failure | Yes (ownership + ordering) |
| T-18 | In-flight messages discarded on unregister | queue retirement | D (data loss) | Low / Low | Explicit operator action; documented trade-off in design | Yes (recorded) |
| T-19 | Audit tampering / publish non-repudiation | `event_redrive_audit`, publish path | T/R | Low / Medium | Redrive audit append-only by convention (shared DSQL role can write — same limitation as ICA TM-05); publish is log-only (correlation id in logs), no DSQL audit — record | Partial (TM-08) |
| T-20 | Dead-letter body read by unauthorized caller | `GET /deadLetter*` | I | Low / Medium | Operator-only (Cedar); bodies are order-adjacent data, operator-readable by design (cockpit surface); no per-consumer scoping in this change — record | Yes (with recorded scope) |
| T-21 | Policy-service outage converts to allow | `galaxy_common.policy` (reused) | R | Low / High | Fail closed: 503, never allow; spec scenario "Policy-service outage fails closed" | Yes (D4; inherited ICA closure) |
| T-22 | Real-IAM gaps invisible to moto tests | provisioning, redrive, sweeper | — | Medium / Medium | Board red-flag m-0015 lesson: design mandates ≥1 real-AWS integration check (register→provision→publish→unregister, sweeper recovery, full demo story) before "done" | Yes (Test design hooks) |

## 4. Galaxy-specific checks

- **SSRF via registry URLs / callback URLs:** N/A and pass — the `callback` is a logical
  SQS target (`sqs:<consumerId>` only); `https:` is rejected with 400; there is no
  outbound HTTP fetch to caller-supplied input anywhere in this change. The design
  correctly defers HTTP callbacks to a later change behind the integration-hub SSRF
  guard (registered hosts only; no private/link-local/metadata ranges).
- **Callback spoofing:** N/A — no HTTP callback endpoints and no HMAC/OAuth verification
  surface in this change. Delivery is intra-AWS (bus → queue), queue policies restricted
  to the rule target role and consumer ESM role; no public queue URLs (build-verify).
- **IDOR:** N/A — hub APIs are operator-scoped infrastructure surfaces; no customer- or
  PM-scoped data is exposed. `listHub`/`listDeadLetter` return all registrations/consumers
  to any operator role — recorded as intended (cockpit surface), not an IDOR.
- **Prompt injection / agent tool overreach:** N/A — no agents or MCP tools in this
  change. Forward note for the agents initiative: the dead-letter API returns raw event
  bodies; when an agent consumes it, those bodies are untrusted tool output and must be
  handled as such.
- **Secrets in step results, logs or events:** no durable steps in this change. Events:
  the publisher-side `assert_no_secrets` guard exists, but the hub boundary — the single
  write path to the bus and the designated enforcement point (ADR-01 rationale) — does
  not re-run it (TM-03). Logs: Powertools redaction inherited; build-verify that no
  envelope body or token is logged at the publish boundary.
- **Mass assignment in TMF PATCH:** N/A — PATCH is deliberately absent; registration is
  immutable (replace = unregister + register); input schema is minimal and
  server-owned fields are not settable from the request.
- **DLQ replay safety (idempotency):** covered — redrive requires `Idempotency-Key`
  (principal-scoped effective keys, ICA TM-01 binding), is audited (operator, time,
  message id, outcome), returns the message to its own consumer's source queue, and
  consumer-side dedupe on `eventId` makes replay effect-free within the 7-day TTL
  (post-TTL caveat recorded, TM-07). Sweeper double-publish is explicitly allowed and
  neutralized by consumer dedupe (spec scenario).

## 5. Findings

| Id | Severity | Area | Owner | Detail and fix guidance |
|---|---|---|---|---|
| TM-01 | **major** | publish authorization | technical-designer | The Cedar policy `permit(principal is Client, action == GalaxyIdentity::Action::"publishEvent")` grants publish to **any** M2M client, and envelope validation checks internal consistency (type↔source component) but never binds the **calling client** to the **claimed** `source` component. A compromised or buggy component can publish events impersonating any other component (e.g. a fake `ProductOrderStateChangeEvent` attributed to product-ordering), and publish is log-only, so repudiation is weak. Fix: either (a) specify per-component M2M clients with a Cedar policy binding the client to its component (e.g. principal context/attribute `component` matched against the envelope `source`, enforced in the handler or policy), or (b) explicitly record the blanket grant as an accepted showcase risk with the compensating controls (M2M-only, internal components, correlation-id logging) — the design currently does neither. |
| TM-02 | **major** | demo publisher invocation path | technical-designer | The design states the demo pair are "internal Lambdas (no HTTP auth)" but the handler table lists `demo-publisher`'s trigger as "HTTP (demo script)". If that means a public function URL, it is an unauthenticated endpoint that writes `demo_outbox` rows and triggers publishes using the publisher's M2M token — a §8.6 violation and a contradiction inside the design. Fix: specify the invocation path explicitly — recommended: the demo script invokes via `aws lambda invoke` (IAM-authenticated, operator-run) or the route sits behind the same JWT-protected API; state that **no function URL is created** for `demo-publisher` or `demo-consumer` (and likewise none for `event-hub-sweeper`), as a build-verification item. |
| TM-03 | minor | hub-boundary secrets guard | technical-designer | The design claims "no secret can ride an event" based on py-common's `assert_no_secrets`, but that guard runs publisher-side only; a direct `POST /publish` caller bypasses it. The hub boundary is the single write path to the bus (ADR-0001) and the designated enforcement point. Fix: add `assert_no_secrets` (or equivalent) to the hub's validation rules as rule 6, rejecting with `400 InvalidEnvelope` naming the offending field; add a unit test. |
| TM-04 | minor | API throttling | technical-designer | The event-hub HTTP API has no stage throttle specified (identity-access shipped 100 rps / 50 burst). Publish and registration are unbounded → cost/DoS exposure on a public endpoint. Fix: apply the same stage throttle to the event-hub API (and note it in the design's Security section). |
| TM-05 | minor | envelope/query size bounds | technical-designer | No maximum lengths on `subject`, query values, or the envelope body. Oversized envelopes pass HTTP but fail `PutEvents` (256 KB entry limit) — the design maps EventBridge throttle/timeout to 503 but not PutEvents parameter rejection, which would surface as a contained 500 for what is a client error. Fix: bound envelope size and query value length at the boundary (400 `InvalidEnvelope`/`InvalidQuery`), and map PutEvents `InvalidParameterException`-class rejections to 400. |
| TM-06 | minor | sweeper stuck-row loop | technical-designer | A permanently malformed outbox row is republished (re-validated) every minute forever, with no max-attempts, quarantine or alarm; and `ORDER BY created_at LIMIT 100` lets ≥100 stuck older rows starve newer ones. Fix: add an attempt counter or `first_failed_at` column to the sweep eligibility (quarantine after N attempts + alarm on `PublishFailures`), or document the acceptance with an alarm requirement. |
| TM-07 | minor | dedupe TTL and shared-table scope | technical-designer | Two recorded limitations: (1) the 7-day dedupe TTL means a redrive or replay after 7 days loses dedupe protection (double effect possible) — record the acceptance (redrive within 7 days is the operational rule); (2) `galaxy-event-dedupe` is shared by all consumers with no per-key IAM scoping (DynamoDB cannot scope per key prefix), so a compromised consumer could clear another consumer's claims — record for the showcase. |
| TM-08 | minor | audit coverage | technical-designer | (1) `event_redrive_audit` is append-only by convention only (shared DSQL role can write/delete — same limitation as ICA TM-05; insert-only DB user is a later hardening item). (2) Publish is not audited in DSQL — caller identity and envelope id exist only in logs; record the acceptance or add a lightweight publish audit if the cockpit later needs it. |

### Accepted risks (recorded, no action)

- In-flight messages discarded on unregister (explicit operator action; documented trade-off).
- `listHub` / `listDeadLetter` are operator-global (no per-consumer scoping) — intended cockpit surface.
- Token revocation window ≤ 60 min (inherited from identity-access).
- `GALAXY_POLICY_FORCE_FAIL` test toggle — availability-only, never set in deployed env.
- EventBridge/SQS/Lambda quotas are far above showcase volumes.
- Real-IAM verification depends on the mandated real-AWS integration checks (m-0015 lesson) — carried into the plan as a task requirement.

## 6. Verdict

**CHANGES_REQUESTED.** Two major design gaps: publish authorization does not bind the
calling M2M client to the claimed source component (TM-01), and the demo publisher's
invocation path is contradictory/likely unauthenticated (TM-02). Six minors recorded
(hub-boundary secrets guard, stage throttle, size bounds, sweeper stuck-row loop, dedupe
TTL/scope, audit coverage). The core controls — fail-closed Cedar, pinned query grammar,
regex-pinned identifiers, SSRF-free callback model, ownership-tagged retirement,
idempotent redrive with audit, and the real-AWS verification mandate — are sound.

```handoff
status: CHANGES_REQUESTED
change: add-event-hub
stage: threat-model
agent: security-reviewer
summary: STRIDE threat model of the event-hub design written. Core controls are sound: fail-closed Cedar authn/authz, pinned query grammar with regex-pinned identifiers, no SSRF surface (sqs: callbacks only), ownership-tagged queue retirement, idempotent audited redrive, and mandated real-AWS IAM checks. Two majors: the publish Cedar grant lets any M2M client impersonate any component's source (no caller-to-component binding, log-only publish), and the demo publisher's trigger is contradictory ("internal, no HTTP auth" vs "HTTP (demo script)") — if a public function URL, it violates §8.6. Six minors recorded.
artifacts:
  - openspec/changes/add-event-hub/factory/threat-model.md
issues:
  - id: threat-model-1
    severity: major
    owner: technical-designer
    detail: design.md Security/Cedar — bind the publishing M2M client to its claimed source component (per-component policies or context match), or explicitly record the blanket Client grant as an accepted risk with compensating controls.
  - id: threat-model-2
    severity: major
    owner: technical-designer
    detail: design.md Handlers — resolve the demo-publisher trigger contradiction: specify an IAM-authenticated invocation (lambda invoke) or JWT-protected route; state no function URL for demo-publisher/demo-consumer/sweeper as a build-verification item.
  - id: threat-model-3
    severity: minor
    owner: technical-designer
    detail: Add assert_no_secrets to the hub-boundary validation rules (rule 6, 400 InvalidEnvelope) so direct POST /publish callers cannot bypass the publisher-side guard.
  - id: threat-model-4
    severity: minor
    owner: technical-designer
    detail: Apply the identity-access stage throttle (100 rps / 50 burst) to the event-hub HTTP API.
  - id: threat-model-5
    severity: minor
    owner: technical-designer
    detail: Bound envelope size and query value length at the boundary; map PutEvents parameter rejections to 400 instead of 500.
  - id: threat-model-6
    severity: minor
    owner: technical-designer
    detail: Sweeper: add max-attempts/quarantine + alarm for permanently malformed outbox rows, or record acceptance; note the LIMIT-100 starvation risk.
  - id: threat-model-7
    severity: minor
    owner: technical-designer
    detail: Record dedupe limitations: 7-day TTL (redrive after TTL loses dedupe protection) and shared-table no-per-key-scoping.
  - id: threat-model-8
    severity: minor
    owner: technical-designer
    detail: Record audit limitations: redrive audit append-only by convention; publish is log-only (no DSQL audit).
questions:
next: factory
```
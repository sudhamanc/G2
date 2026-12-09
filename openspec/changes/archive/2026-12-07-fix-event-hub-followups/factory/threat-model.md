# Threat model: fix-event-hub-followups

Mode: `threat-model` (post-LLD). Inputs: `proposal.md`, `design.md` (HLD D1–D5 + LLD),
`specs/event-hub/spec.md`, `contracts/openapi/event-hub.yaml` (description-only touch-up),
delivered code in `services/event-hub/src/event_hub/` and `infra/lib/event-hub-stack.ts`,
AGENTS.md §8.6 (binding). Precedent: the archived `add-event-hub` threat model
(T-1…T-22, TM-01…TM-08 all closed) — its closures are inherited because this change
reuses the delivered auth (`galaxy_common.auth`), `tmf_handler`, idempotency gateway
(ICA-03), query grammar, ownership-tag rule and compensation pattern unchanged.

This model covers the **new/changed surfaces only**: the probe queue + canary messages
(D1), the target swap (D1), `DeleteRule` replacing `DisableRule` (D2), the sweeper
orphan-rule reconciliation pass (D3), and the new 503 error path. Unchanged surfaces
(publish boundary, dead-letter/redrive, dedupe, outbox sweeper republish) keep the
add-event-hub closures; they are re-checked for interaction effects only.

## 1. Assets and data classification

| Asset | Classification | Where it lives | Notes |
|---|---|---|---|
| Probe queue contents (canary messages) | **Synthetic markers only — no PII, no secrets by construction** | New shared SQS queue `galaxy-eventhub-_probe`, 300 s retention | Content = `detail.canary=true`, `subscriptionId` marker (server-generated UUID), and match fields derived from **already-validated** query values (≤256 chars, grammar-pinned, already stored in DSQL and embedded in the rule pattern). The marker is operator-visible anyway via `listHub`. |
| Hub registrations (`event_subscription`) | Integrity-critical routing data (unchanged) | DSQL | No schema change. The active row now lives up to ~20 s longer (verification window) — see TM-F2. |
| Bus rules (`galaxy-eventhub-*`) | AWS delivery infrastructure — **the hub IAM role remains the high-value target** | EventBridge custom bus | Lifecycle changes: rule **deleted** (not disabled) on unregister/compensation (D2); sweeper can delete rules (D3). A bug in either path can stop an active registration's delivery — the design's mitigations (name derived from the row, never scan-and-delete; tag + active-row check; per-rule containment; logging + metrics) are assessed in T-2/T-3 below. |
| Probe queue + its resource policy | AWS delivery infrastructure | SQS, CDK-provisioned | Name `galaxy-eventhub-_probe` is **collision-proof by grammar** (verified: consumer grammar `^sqs:([a-z][a-z0-9-]{1,39})$`, `provisioning.py:87` — underscore invalid, so no consumer registration can produce this name, while the name still matches the delivered `galaxy-eventhub-*` SQS IAM namespace, `event-hub-stack.ts:409`). |
| Idempotency records | Operational (unchanged) | DynamoDB | The 503 path deliberately does **not** consume the key (ICA-03, verified in `handler.py:208–213`: `TmfApiError` propagates through the gateway as an exception) — retry converges. |
| M2M secrets, tokens, Cedar policies | Unchanged | Secrets Manager / Cognito / VP | No new secrets, no SSM params, no new policy-store changes. |

No durable executions in this change → "secrets in step results" is N/A. The canary
does **not** pass through the publish boundary's `assert_no_secrets` (it is an internal
probe via direct `PutEvents`, not a platform event) — assessed in T-11 and TM-F4.

## 2. Trust boundaries and entry points

| Boundary / entry point | Exposure | Controls (this change) |
|---|---|---|
| Operator → `POST /hub` (registration) | Public HTTP API, unchanged | Unchanged: handler-side JWT + fail-closed Cedar `registerHub`, `Idempotency-Key` required, query grammar + bounds (delivered T-6/TM-05). **Changed inside:** the handler now holds the request up to ~20 s (activation window) and can return a new 503 reason. |
| Operator → `DELETE /hub/{id}` (unregistration) | Public HTTP API, unchanged | Unchanged authn/authz. **Changed:** `DeleteRule` replaces `DisableRule`; rule name derived from the registration row (never scan-and-delete). |
| Registration handler → EventBridge (`PutRule` probe-targeted, `DescribeRule`, `PutEvents` canary, `PutTargets`/`RemoveTargets` swap, `DeleteRule` compensation) | AWS-internal | **New grants, least privilege:** API function adds `events:DeleteRule` + `events:RemoveTargets`, removes `events:DisableRule` (no caller remains); all scoped to the hub's rule namespace, both ARN forms (`rule/<name>`, `rule/<bus>/<name>`), as delivered. |
| Registration handler → probe queue (`ReceiveMessage`/`DeleteMessage`) | AWS-internal | Covered by the delivered `galaxy-eventhub-*` SQS grant (no new resource-ARN grant needed — verified). Only the hub role holds the wildcard SQS grant; consumer ESM roles are per-queue. |
| Sweeper → EventBridge (`ListRules`, `ListTagsForResource`, `DeleteRule`) | AWS-internal (no HTTP surface — delivered TM-02 closure holds) | **New statement:** `ListRules` on the bus ARN, `ListTagsForResource` on `rule/galaxy-events/galaxy-eventhub-*`, `DeleteRule` both ARN forms scoped to the hub namespace. DSQL grant unchanged (reconciliation reads `event_subscription` via the existing `idx_event_subscription_consumer` index, parameterized). |
| Bus → probe queue (canary delivery) | AWS-internal | Probe queue resource policy mirrors the delivered demo-queue pattern: Allow `events.amazonaws.com` → `sqs:SendMessage` with `aws:SourceAccount` + `aws:SecureTransport`, plus the SSL-only deny (SQS4). No DLQ (synthetic content has nothing to redrive). No public queue URL. |
| Bus → other consumers' queues (canary side-effect) | AWS-internal | **Not fully closed:** a consumer whose rule pattern matches the canary (same `eventType` suffix, or matching `source` prefix/component) receives the canary on its own queue during the verification window — see TM-F1. |
| Handler → Verified Permissions | AWS-internal | Unchanged: fail closed (503, never allow). The new 503 reasons are downstream-unavailability outcomes, not authz outcomes. |

Not applicable (unchanged from add-event-hub): outbound HTTP to caller-supplied URLs
(no SSRF surface — `sqs:` callbacks only); HTTP callback/webhook endpoints; agents/MCP
tool changes (register/unregister MCP exposure unchanged — same operations, same shapes);
TMF PATCH (registration remains immutable).

## 3. STRIDE table

| # | Threat | Element | S/T/R/I/D/E | Likelihood / Impact | Required mitigation | Design covers? |
|---|---|---|---|---|---|---|
| T-1 | Forged token / cross-kind principal on the changed registration path | `POST /hub`, `DELETE /hub/{id}` | S | Low / High | Unchanged delivered controls (RS256 pinning, `token_use`, principal-kind rules, required-by-default auth — ICA TM-01/02, add-event-hub T-1/T-2/T-4 closures). This change touches no auth code. | Yes (inherited, unchanged) |
| T-2 | **`DeleteRule` bug stops an active registration's delivery** (less conservative than `DisableRule`) | unregister handler, compensation path | D/T | Low / High | Design › Risks: the unregister path derives the rule name **from the registration being unregistered** (never scan-and-delete); compensation deletes the rule it just created (deterministic name from the row); every deletion logged with correlation id + metriced. Verified: `_compensate` (`subscriptions.py:257`) already receives the provisioning record and only touches `record["rule_name"]`. | Yes (design › Risks; LLD › Handlers) |
| T-3 | **Sweeper deletes a rule that should stay** (wrong orphan verdict) | `reconcile_rules_once` | T/D | Low / High | Three independent guards: (1) `ListRules(NamePrefix="galaxy-eventhub-")` — only the hub's namespace; (2) `ListTagsForResource` ownership check — `owner=event-hub` required, foreign rules kept; (3) consumer-scoped DSQL lookup of an **active** row — kept if any active row exists for the consumer (consumer-scoped, not row-scoped, so an in-flight retry's new row protects its rule). Invalid consumer ids in rule names are grammar-checked and skipped. Per-rule try/except containment. | Yes (LLD › Workflows › Reconciliation; › Data model) |
| T-4 | Canary spoofing — attacker injects a `canary:true` message to fake a successful activation | probe queue | S | Low / Low | The probe queue has no external write path: only EventBridge rules **targeting it** can deliver to it, and only hub-created rules target it. A forged message would also need the server-generated `subscriptionId` marker (UUID, not exposed before acknowledgment). Worst case if both were defeated: verification passes early on a rule that is already `ENABLED` and correctly patterned — no privilege gained. Non-matching messages are left alone (visibility timeout returns them). | Yes (design › Handlers › verify_activation; probe-queue policy) |
| T-5 | Canary confused with a platform event by a consumer | canary envelope | S/T | Low / Medium | Three discriminators: `detail.canary == true`; `detail-type` in the `galaxy.eventhub.canary.*` namespace (platform types are `galaxy.<component>.<EventType>` — the canary's 4-segment type cannot match the publish-boundary type regex `^galaxy\.[a-z0-9-]+\.[A-Za-z][A-Za-z0-9]*Event$`, `publish.py:84`); published only while the rule targets the probe. **Residual:** the design's claim that the canary "never reaches a consumer queue" is too strong — consumers with an identical query filter match the canary's pattern and receive it on their own queues (TM-F1, minor). | **Partially** (TM-F1: wording correction + consumer guidance needed) |
| T-6 | Query-string injection into rule patterns / canary synthesis / DSQL | registration `query` | T | Low / Medium | Unchanged delivered grammar (5 keys, single exact-match values, bounds ≤256/≤2048). The canary is synthesized **as a JSON structure from validated values only** (never string-concatenated — delivered T-6 rule extended to the canary); derivation mirrors `derive_rule_pattern` precedence exactly. The reconciliation DSQL lookup is parameterized and consumer-scoped. | Yes (LLD › Handlers › canary; › Data model) |
| T-7 | SSRF via the new surfaces | canary publish, probe poll | S | Low / High | N/A and pass: the canary is published via the AWS SDK `PutEvents` on the hub bus (no URL); the probe poll is `ReceiveMessage` on a CDK-provisioned queue ARN. No outbound HTTP fetch anywhere in this change; SSRF posture unchanged (`sqs:` callbacks only). | Yes (design › Security) |
| T-8 | Registration DoS via the longer activation window (Lambda seconds burned per registration; probe-queue churn) | `POST /hub` | D | Low / Low | Operator-only (Cedar `eventOperator`); one-active-per-consumer (409); delivered stage throttle 100 rps / 50 burst; the 20 s budget is hard-bounded by a single `time.monotonic()` deadline inside the 30 s Lambda timeout; showcase volumes are a handful of consumers. Probe queue: 300 s retention drains it; only hub rules can write to it. | Yes (delivered throttle + design › NFRs) |
| T-9 | **Stale active row after a hard Lambda kill mid-verification** (compensation never runs) → retry blocked by the 409 guard until manual cleanup | registration lifecycle | D | Low / Medium | The 20 s activation budget sits inside the 30 s Lambda timeout, so the deadline (→ compensate → 503) fires before a runtime kill in the normal case; the delivered insert-then-provision window has the same class (widened from ms to ≤20 s). The sweeper reconciliation deletes **rules**, not rows — it does not retire stale rows. Residual recorded as TM-F2 (minor): document the window; optional later hardening is a stale-row takeover/retire path. | **Partially** (TM-F2: record + optional hardening) |
| T-10 | Sweeper reconciliation races an in-flight registration retry | `reconcile_rules_once` vs register | D | Low / Low | Design › LLD › Data model: the row is inserted **before** the rule exists, so an existing rule always has an active row to find at lookup time; a `DeleteRule` racing a retry's `PutRule` is re-converged by the retry (worst case: one spurious 503, key not consumed, retry converges — deterministic names). Accepted (TM-F3, recorded). | Yes (with recorded residual) |
| T-11 | Secrets riding the canary / into probe-queue logs | canary synthesis | I | Low / Medium | The canary bypasses the publish boundary's `assert_no_secrets` (internal probe, not a platform event) — but its content is bounded by construction: the `subscriptionId` marker (UUID) plus match fields derived from grammar-pinned, ≤256-char query values that are **already** stored in DSQL and embedded in the rule pattern. Operators (the only principals who can set query values) are Cedar-gated and trusted. Probe-queue retention is 300 s; the queue is hub-owned. Recorded as TM-F4 (accepted). | Yes (with recorded acceptance) |
| T-12 | Internal AWS error detail leaked through the new 503s | error model | I | Low / Medium | Design › Error model: downstream EventBridge/SQS `ClientError`s inside the verification block are **not** mapped to raw codes — they raise through compensation and surface as the fixed-reason 503s (`DeliveryActivationTimeout`, `DeliveryPolicyNotApplied`) or the delivered 500. The 503 reasons are fixed strings; the TMF `Error` body never echoes internal detail. Contract examples carry only the two fixed reasons. | Yes (LLD › Error model; contract) |
| T-13 | IAM over-grant in the CDK deltas | `infra/lib/event-hub-stack.ts` | E | Low / High | Design › Security and IAM: API function adds exactly `events:DeleteRule` + `events:RemoveTargets` and **removes** `events:DisableRule` (no caller remains — least privilege); both scoped to the hub's rule namespace, both ARN forms, as delivered. Sweeper adds exactly `ListRules` (bus ARN), `ListTagsForResource` (tag-check ARN form), `DeleteRule` (hub namespace). Probe-queue policy mirrors the delivered demo-queue pattern + SSL deny (SQS4); `cdk-nag` clean is a build task; no IAM users; all resources tagged. **Build-verify item:** confirm the synthesized policy contains no `DisableRule` and no grant beyond the listed deltas. | Yes (design › CDK changes; verify at build) |
| T-14 | Probe-queue name collision / namespace confusion | `galaxy-eventhub-_probe` | T | Low / Medium | Collision-proof by grammar (verified against `provisioning.py:87`): the underscore is invalid in the consumer grammar, so no consumer can produce the name; reconciliation matches rules by prefix + ownership tag, never by queue name (design › Risks). The name still matches the delivered `galaxy-eventhub-*` SQS IAM namespace, so no new resource-ARN grant is needed. | Yes (design › Security and IAM; verified) |
| T-15 | Concurrent registrations cross-contaminating the shared probe queue | `verify_activation` stage B | D | Low / Low | Marker check is per-registration (`canary == true` **and** `subscriptionId == <this id>`); non-matching messages are left alone and return via the 5 s visibility timeout. Residual: a canary held invisible by a concurrent poller could cause one spurious stage-B timeout → 503 → retry converges (recorded, TM-F5). | Yes (with recorded residual) |
| T-16 | Delivered closures regressed by the change | publish boundary, redrive, dedupe, sweeper republish | — | Low / High | This change touches none of those code paths: no envelope/outbox/validation change, no redrive/dedupe change, reconciliation runs **after** the outbox sweep in its own try/except (a reconciliation failure never affects republish totals — LLD › Handlers › sweeper). The add-event-hub T-3…T-22 closures stand. | Yes (design › Handlers; Non-Goals) |

## 4. Galaxy-specific checks

- **SSRF via registry URLs:** N/A and pass — no outbound HTTP fetch in this change; the
  canary is an SDK `PutEvents` call on the hub bus; the probe poll is an SDK
  `ReceiveMessage` on a CDK-provisioned queue. Callbacks remain `sqs:`-only (`https:`
  rejected 400, delivered).
- **Callback spoofing (HMAC/OAuth, replay):** N/A — no HTTP callback endpoints; delivery
  is intra-AWS (bus → queue) under the delivered queue-policy posture; the probe queue
  adds the same policy pattern (SourceAccount + SecureTransport + SSL deny).
- **IDOR (PM sees only assigned customers):** N/A — hub APIs are operator-scoped
  infrastructure surfaces; no customer/PM-scoped data is exposed or changed.
- **Prompt injection through tool outputs / agent tool overreach:** N/A — no agent or MCP
  change (register/unregister MCP exposure unchanged). Forward note for the agents
  initiative: the two new 503 reasons and the canary are new tool-output values; when an
  agent consumes hub APIs, treat them as untrusted data (the canary must never be acted
  on as a platform event — `detail.canary` is the discriminator).
- **Secrets in durable step results, logs or events:** no durable steps in this change.
  Events: the canary carries no secrets by construction (T-11/TM-F4); the publish
  boundary's `assert_no_secrets` is unchanged and untouched. Logs: deletions are logged
  with correlation id + metrics only (`OrphanRulesDeleted`, `ReconcileErrors`,
  `OrphanQueue`) — no envelope bodies, no tokens; Powertools redaction inherited.
- **Mass assignment in TMF PATCH:** N/A — PATCH remains deliberately absent; registration
  is immutable; `HubCreate` accepts only `callback` (+ optional `query`); the 503 path
  adds no settable fields.
- **DLQ replay safety (idempotency):** unchanged and pass — redrive still requires
  `Idempotency-Key` (principal-scoped), is audited, returns to the source queue, and
  consumer dedupe neutralizes replay. The probe queue deliberately has **no DLQ**
  (synthetic content, nothing to redrive) — correct. The registration 503 path does not
  consume the idempotency key (ICA-03, verified in `handler.py`), so client retries
  converge through deterministic rule/queue names.

## 5. Findings

All findings are **minor**; none blocks the build. TM-F1 and TM-F2 are posted to the
board as non-blocking challenges to `technical-designer` (design-wording corrections to
fold into `design.md` at the next touch); TM-F3/TM-F4/TM-F5 are recorded acceptances.

| Id | Severity | Owner | Area | Detail and fix guidance |
|---|---|---|---|---|
| TM-F1 | minor | technical-designer (design wording); backend-developer (demo consumer at build) | Canary reach (T-5) | The design states the canary "never reaches a consumer queue" and that "probe-first targeting guarantees" consumers cannot be confused (design › Events; › Security). That is true only for the **registering** consumer's rule (probe-targeted during verification). Any **other** consumer whose rule pattern matches the canary — same `eventType` suffix (canary `detail-type` = `galaxy.eventhub.canary.<X>` matches suffix `.X`), or a `source` prefix/component filter matching the canary's `Source` — receives the canary on its own queue during the verification window. Impact is low (synthetic marker, no PII/secrets, `detail.canary` discriminates), but the claim is inaccurate and the demo consumer processes events it receives. Fix: (1) correct the design wording — the canary *may be observed by consumers with identical query filters*; `detail.canary == true` is the discriminator; (2) build task: the demo consumer (and any future consumer) skips messages with `detail.canary == true`. |
| TM-F2 | minor | technical-designer (record); factory (optional hardening) | Stale active row on hard kill (T-9) | A hard Lambda kill mid-verification (runtime kill, deploy during the window — not the deadline path) leaves an `active` row with no consumer target (or no rule); the client retry then hits the one-active-per-consumer 409 guard until manual row retirement. The sweeper reconciliation deletes rules, not rows. The 20 s budget inside the 30 s timeout makes this unlikely, and the delivered insert-then-provision flow has the same class (window widened from ms to ≤20 s). Fix: record the residual window in design › Risks; optional later hardening — a registration retry (or the reconciliation pass) may retire/take over a stale active row for the same consumer when no rule exists or the rule still targets the probe and the row is older than the activation budget. Not required for this change. |
| TM-F3 | minor (recorded acceptance) | — | Reconciliation race (T-10) | A `DeleteRule` racing a concurrent re-registration's `PutRule` can cause one spurious 503 on the new registration; the retry re-converges (deterministic names, key not consumed). The design already acknowledges this (LLD › Data model). No action. |
| TM-F4 | minor (recorded acceptance) | — | Canary content provenance (T-11) | The canary bypasses the publish boundary's `assert_no_secrets` but its content is bounded by construction (UUID marker + grammar-pinned ≤256-char query values already persisted in DSQL and embedded in the rule pattern; operators are Cedar-gated). Probe retention 300 s, hub-owned queue. No action. |
| TM-F5 | minor (recorded acceptance) | — | Shared probe queue contention (T-15) | A canary held invisible by a concurrent registration's poller can cause one spurious stage-B timeout → 503 → retry converges. Marker check prevents cross-registration confusion. No action. |

### Threat-model mitigations verified (for the code-review stage)

The code review (`review-security`) must verify, against the built code:

1. **T-2:** unregister and compensation call `delete_rule` with the name derived from
   the registration row; no scan-and-delete anywhere; `disable_rule` removed from the
   protocol and no caller remains.
2. **T-3:** reconciliation enforces prefix + `owner=event-hub` tag + active-row check +
   grammar check + per-rule containment; the DSQL lookup is parameterized and
   consumer-scoped.
3. **T-5/TM-F1:** canary synthesized as a JSON structure from validated values only;
   `detail.canary` + `galaxy.eventhub.canary.*` namespace present; demo consumer skips
   canaries (if TM-F1 guidance adopted).
4. **T-9:** the single `time.monotonic()` deadline bounds all verification stages;
   expiry routes through `_compensate` (delete rule, delete hub-owned queues, retire
   row) and raises `TmfApiError(DOWNSTREAM_UNAVAILABLE)` — key not consumed.
5. **T-12:** no raw AWS error codes leak through the 503 path.
6. **T-13:** `cdk synth` shows the API function with `DeleteRule`/`RemoveTargets` and
   **without** `DisableRule`; the sweeper with exactly `ListRules`/`ListTagsForResource`/
   `DeleteRule` scoped as designed; probe queue policy = Allow EventBridge
   `SendMessage` (SourceAccount + SecureTransport) + SSL deny; `cdk-nag` clean; all new
   resources tagged.
7. **T-14:** probe queue name is `galaxy-eventhub-_probe` (underscore) and the consumer
   grammar still rejects underscores.
8. **T-16:** the reconciliation runs after the outbox sweep in its own try/except; no
   publish/redrive/dedupe path changed.

## 6. Accepted risks (recorded, no action)

- TM-F3/TM-F4/TM-F5 above (spurious-503 races; canary content provenance; probe-queue contention).
- The canary proves point-in-time matching, not future bus behavior — the post-ack
  m-0082 anomaly class is out of scope per the proposal (accepted there; the spec fixes
  the acknowledgment contract, not the mechanism).
- Events published during the verification window are pre-acknowledgment and go only to
  the probe queue (design › Risks — accepted; the window is seconds).
- In-flight messages discarded on unregister (delivered T-18 trade-off, unchanged).
- The real-AWS forced-timeout check is replaced by unit-fake coverage (LLD deviation
  recorded, board m-0312): a deployed Lambda cannot have a test-only toggle per test,
  and the canary is synthesized to match any valid pattern by construction. The
  compensation code path is exercised deterministically by the unit fakes; the
  real-AWS suite covers happy path, rule removal and re-registration. Accepted.

## 7. Verdict

**PASS.** No blocker or major finding: every required mitigation for the new/changed
surfaces is present in the design (name-derived `DeleteRule`, three-guard reconciliation,
grammar-proof probe-queue name, JSON-structured canary from validated values, fixed-reason
503s with no internal-detail leak, least-privilege IAM deltas with `DisableRule` removal,
key-unconsumed 503 via ICA-03). Five minors are listed: TM-F1 and TM-F2 are design-wording
/record corrections posted to the board for `technical-designer` (non-blocking); TM-F3/4/5
are recorded acceptances. `npx openspec validate fix-event-hub-followups --strict` passes.

```handoff
status: PASS
change: fix-event-hub-followups
stage: threat-model
agent: security-reviewer
summary: Threat model complete for the new/changed surfaces (probe queue + canary, target swap, DeleteRule grant, sweeper reconciliation, 503 path) with a 16-row STRIDE table and all Galaxy-specific checks. No blocker/major: the design's mitigations are sound — name-derived DeleteRule (never scan-and-delete), three-guard orphan reconciliation (prefix + owner tag + active-row), grammar-proof probe-queue name (verified against the delivered consumer regex), JSON-structured canary from validated values, fixed-reason 503s with no AWS-error leak, least-privilege IAM deltas removing DisableRule, and the key-unconsumed 503 via ICA-03 (verified in handler.py). Five minors: TM-F1 (canary can reach consumers with identical query filters — design wording correction + demo-consumer skip) and TM-F2 (stale active row on hard Lambda kill — record residual) posted as non-blocking board challenges to technical-designer; TM-F3/4/5 recorded acceptances. openspec validate --strict passes.
artifacts:
  - openspec/changes/fix-event-hub-followups/factory/threat-model.md
issues:
  - id: threat-model-1
    severity: minor
    owner: technical-designer
    detail: TM-F1 — design › Events/Security overstates that the canary never reaches a consumer queue; consumers with an identical query filter (same eventType suffix or matching source prefix) receive it during verification. Correct the wording (detail.canary is the discriminator) and add a build task for the demo consumer to skip detail.canary==true messages. Non-blocking.
  - id: threat-model-2
    severity: minor
    owner: technical-designer
    detail: TM-F2 — a hard Lambda kill mid-verification leaves a stale active row that blocks retry with 409 until manual cleanup; the sweeper reconciliation retires rules, not rows. Record the residual window in design › Risks; optional later hardening (stale-row takeover/retire). Non-blocking.
questions:
next: factory
```
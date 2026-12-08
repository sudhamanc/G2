# Threat model: add-nrm-simulator-and-billing-bridge (LEAN pre-build sketch)

Mode: `threat-model` (FAST-TRACK). This is a **lean sketch**, not the full
STRIDE threat model: it records the pre-build security concerns the build must
internalize so flaws are not built in. **The full STRIDE threat model and the
security code review are deferred to post-build (before archive)** per the
fast track — this file will be expanded then.

Inputs: `design.md` (combined HLD+LLD, D1–D13, §11), `proposal.md`,
`specs/billing-bridge/spec.md` (17 scenarios), `specs/simulators/`,
AGENTS.md §7/§8.6, `galaxy-integration-hub` skill. Precedents: inventory-sync
threat model (TM-IS-01…04 split-secret topology, TM-IS-04 per-function secret
scoping), CPQ simulator (TM-CPQ-01 `url_guard`).

## Assets

| Asset | Classification | Where |
|---|---|---|
| Billing instructions + billing-state projections | Business-confidential (order-item, billing-account refs; no PII in the walking skeleton) | DSQL `billing_instruction` / `billing_state` / `billing_fallout` |
| NRM connector API key, callback HMAC secrets, M2M client secret | Secrets — **Secrets Manager only**, ARN references only | `galaxy/dev/billing-bridge/*`, `galaxy/dev/nrm-simulator/*`, hub registry namespace |
| Charge state in the billing system | Money-affecting — a double charge or a missed stop is a revenue defect | NRM (simulator now; live later) |
| Events (`BillingInstructionStateChangeEvent`, `CustomerBillStateChangeEvent`) | Business-confidential; `assert_no_secrets` before every outbox row | EventBridge bus |

## Key threats and the mitigations the build MUST implement

Each row: threat → required mitigation → design coverage (design.md ref).

1. **Unauthorized charge start/stop.** Anyone with a token creating or
   cancelling instructions, or a machine retrying a failed instruction.
   → Handler-side JWT + **fail-closed Cedar** `submitBillingInstruction` /
   `manageBillingInstruction` (deny → 403 + audit; VP down → 503, never
   allow); **retry additionally requires a user principal** (handler-side
   `cognito:groups` check — a machine never retries); reads auth-only.
   → Covered: D10, §5.1, §11. Build must not skip the user-principal check on
   retry and must not let Cedar errors fall open.

2. **Double-charge on retry / redelivery.** Same instruction submitted twice
   (sync + async under different principals), sweeper re-dispatch, or a
   redelivered confirmation applying twice.
   → Three layers, all required: (a) DSQL `UNIQUE(idempotency_key)`
   cross-entry/cross-principal guard on `billing_instruction`; (b) hub
   principal-scoped idempotency wrap (failed results do not consume the key);
   (c) billing system idempotency (simulator `IDEM#` records + the
   `CHARGEIDX#orderitem#` duplicate-start guard). Confirmations are idempotent
   by construction: guarded `UPDATE … WHERE state='sent'`, `rows_affected=0`
   → no-op. → Covered: D3, D7, §2, §3.4, §9.3. Build must never re-dispatch
   with a *new* key.

3. **PONR violation — charge mutation past dispatch.** Cancelling a dispatched
   instruction, or mutating a confirmed charge in place.
   → PONR is dispatch: cancel is a guarded `accepted → cancelled` only;
   `sent`/`confirmed`/`failed` → 409 `PastPointOfNoReturn`, instruction
   unchanged; post-confirmation cancellation is a **new charge-stop
   instruction** (its own key), and charge-stop requires an `active` billing
   state (else 409 `StateConflict`). → Covered: D8, §3.2 step 4.

4. **Callback spoofing / replay.** Forged or replayed confirmations to
   `POST /callbacks/billing-bridge`.
   → HMAC-SHA256 over `"<timestamp>.<body>"`, 5-minute replay window,
   constant-time compare, closed payload model, unknown external ref → 404 +
   log. **Split-secret topology (TM-IS-01):** receiver secret
   `galaxy/dev/billing-bridge/callback-hmac` read **only** by the API
   function's role (TM-IS-04 — not on consumer/sweeper); the NRM simulator
   signs to the hub's receiver with the *registry entry's* callback secret and
   never holds the receiver secret. → Covered: D11, §5.4, §11, §10 IAM.

5. **SSRF.** Outbound NRM calls, the simulator's admin-configurable
   `callbackUrl`, and any caller-supplied URL.
   → The bridge fetches **no caller-supplied URL** — the only outbound calls
   are fixed hub/publish/catalog URLs from stack config; the hub's delivered
   SSRF guard covers the simulator/live target (invoke + poll status path).
   The simulator's `callbackUrl` uses the CPQ `url_guard` pattern at
   **config-write AND every send** (https-only; private/loopback/link-local/
   metadata/unique-local rejected; redirects re-validated; resolution failure
   fails closed). → Covered: §11, §9.3, Risks (TM-CPQ-01 residual DNS TOCTOU,
   bounded by the admin-only surface).

6. **Secret leakage.** Credentials in code, env files, logs, events, error
   bodies, or the repo.
   → Secrets Manager ARNs only; `assert_no_secrets` on every outbox envelope
   before the row is written; M2M token/secret never logged, cached or
   returned; `last_error`/fallout `reason` carry classified hub errors, never
   raw payloads with credentials; `X-Correlation-Id` substituted, never echoed
   raw. Build must run the secrets grep (`git grep -nE "(api[_-]?key|secret|
   password|token)\s*[:=]"`) clean at review. → Covered: §8, §11, §12.

7. **Input validation / mass assignment on TMF666/678 bodies.**
   → Closed Pydantic models (`extra=forbid`) at every boundary; contract
   `additionalProperties: false` so Schemathesis exercises it; `kind` enum,
   required-field rules per kind (charge-start needs billingAccount +
   chargeStartDate; charge-stop rejects `externalChargeRef` on start);
   parameterized SQL only; no `eval`/`exec`; JSONata mappings run data-only
   with a time limit (delivered hub). → Covered: §3.2, §13, §4.3.

8. **Billing-account reference integrity.** party-account is the source of
   truth; Galaxy does not own the account. The design accepts
   `billingAccountId` from the submitter payload and does **not** verify it
   against party-account at submission.
   → **Pre-build decision (flagged, not blocking):** either (a) verify the
   reference exists via a party-account read at submission (adds a dependency
   + failure mode), or (b) record it as an accepted showcase risk — the
   submitter is a trusted system caller (Cedar-gated) and the reference is
   audit-recorded. The build must at minimum **record the submitted reference
   verbatim for audit** and must not invent or mutate it. Full decision at the
   post-build threat model.

9. **Simulator must not become a production path.** The NRM simulator has an
   admin control API (scenario switching, reset, seed) and resettable charge
   history — dangerous if reachable in a real flow.
   → Control API `/_sim/nrm/*` admin-Cognito-JWT protected (delivered `admin`
   role, no new Cedar policy); data API behind the registry `X-Api-Key`;
   simulator deployed only to dev; registry `mode: simulator` — the live swap
   is the demo moment, configuration-only. Build must not expose the control
   API on any non-admin path or share its state table with the bridge.
   → Covered: D11, §9.1, §9.3.

10. **Async channel trust gap (known, accepted).** The SQS intake queue is
    IAM-only — `SendMessage` from the submitter execution role is the
    authorization boundary; messages carry no caller token, so a principal
    with `sqs:SendMessage` can submit under any idempotency key. The submitter
    role's trust is **account root** (dev harness; change 6 revisits).
    → Accepted for the showcase (design Risks, inventory-sync precedent).
    Build must keep the queue policy scoped to the queue ARN (never a
    wildcard) and the consumer role to Receive/Delete only. Recorded here so
    the post-build threat model re-examines the account-root trust.

11. **Least-privilege IAM.** Three functions with different secret scopes:
    API fn (receiver secret + M2M secret + idempotency table), consumer
    (M2M secret only), sweeper (M2M secret only), simulator (its API key +
    registry callback secret only — never the receiver secret).
    → Covered: §10 IAM grants (TM-IS-04). `cdk-nag` must stay clean; no
    wildcard secret/queue/table scopes.

## Out of scope for this change (seams noted)

No UI, no agents/MCP tools, no durable executions (D6 — plain Lambdas +
sweeper), no PATCH surface (no mass-assignment vector), no customer-scoped
reads yet (customer scoping arrives with changes 19–23; reads are auth-only
today — recorded, revisit then).

## Deferral note

Full STRIDE table, contract-level review and the security code review
(`factory/review-security.md`) are **deferred to post-build, before archive**
per the fast track. This sketch is the build's checklist.

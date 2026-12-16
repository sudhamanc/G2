# Threat model: add-fulfillment-simulators (Cosmos + OSO fulfillment simulators)

Mode: `threat-model` (post-LLD, pre-build). Inputs: `proposal.md`,
`design.md` (HLD + LLD 18 sections, board m-1588/m-1591),
`specs/simulators/spec.md` (17 scenarios),
`contracts/openapi/simulators/cosmos.yaml` + `oso.yaml` (13 operations each),
`docs/adr/0021-fulfillment-simulator-callback-delivery.md`, AGENTS.md §7/§8.6/§2.3,
`galaxy-integration-hub` skill. Precedents verified in delivered code: hub callback
receiver (`services/integration-hub/src/integration_hub/receiver.py`), CPQ/NRM
`url_guard` (`simulators/{cpq,nrm}/src/*/url_guard.py`), NRM `sign_callback`
(`simulators/nrm/src/nrm_simulator/callback.py`), `galaxy_common.auth` JWT
verification, CPQ `_require_admin` gate (`simulators/cpq/src/cpq_simulator/router.py`),
NRM simulator stack secret creation (`infra/lib/nrm-simulator-stack.ts`).

Weighting (per handoff): callback-signing forgery/replay, control-API authorization,
SSRF. Companion artifact at build review: `factory/review-security.md`.

## 1. Assets and data classification

| Asset | Classification | Where | Notes |
|---|---|---|---|
| Vendor API key (per system) | Secret — Secrets Manager only | `galaxy/dev/<cosmos\|oso>-simulator/api-key` (+ hub-managed registry mirror namespace) | Generated random 64-char value (`generateSecretString` — verified in the NRM/CPQ/inventory precedent stacks; "placeholder" means human-replaceable, the value is random and immediately functional); ARN references only; hub reads it to authenticate, router role reads it to verify |
| Registry callback HMAC secret (per system) | Secret — Secrets Manager only | `galaxy/dev/integration-hub/registry/<cosmos\|oso>/callback-hmac` (hub-managed namespace; created by the simulator stack, forward obligation: the hub adopts, not duplicates) | The dispatcher signs its callbacks to the hub with this; **never** any receiver secret (split-secret topology, tighter than NRM) |
| Simulated work data (order-item refs, site refs, work parameters, outcome plans) | Synthetic demo data — no PII, no customer data | `cosmos-simulator-state` / `oso-simulator-state` (DynamoDB, TTL 30 d on run items) | Simulator-owned; no other component reads it; not a production path |
| Work history records (kind, refs, scenario, status, idempotency key, delivery result, timestamps) | Ephemeral, demo-only | `RECORD#` items + GSI1, TTL 30 d | Admin-gated reads; `fields=` allow-lists |
| Config (scenario, seed, latency, failureRate, callbackDelayMs, callbackUrl, timeoutHoldMs) | Low-sensitivity operational config | `CONFIG#global` | `callbackUrl` is the hub receiver's public URL — visible to admin callers only |
| Idempotency keys, correlation ids, work ids | Non-sensitive identifiers | `IDEM#`, `FAILSEEN#`, work/record items | Deterministic derivations (sha256) — see T-18 |
| Simulator execution roles (IAM) | Platform credential | router / dispatcher / seed / scheduler-invoke roles | Split least-privilege per function (§9 IAM table) |

No events, no durable executions, no DSQL, no customer-scoped data in this change —
the leakage surfaces are logs, records, callback payloads and API responses only.

## 2. Trust boundaries and entry points

| Boundary / entry point | AuthN | AuthZ | Notes |
|---|---|---|---|
| integration-hub → vendor work API (`POST /v1/workOrders|provisioningJobs`, `GET …/{id}`, listing, `POST …Cancellations`) | `X-Api-Key` (constant-time compare vs the Secrets Manager value; gate order step 1 — a 401 writes no record, no state) | none beyond the key | The registry entry's key; vendor-style errors; the hub applies its own registry timeouts, rate limit and SSRF guard on this leg |
| operator/test → control API `/_sim/<cosmos\|oso>/*` (config GET/PUT, scenarios, workTypes, seed, reset, workRecords) | Cognito JWT, handler-side (`galaxy_common.auth`: RS256 vs cached JWKS, `iss`, `exp/nbf/iat`, `token_use=access`, audience = PKCE web client) | delivered `admin` role, fail-closed per-operation (`"admin" in caller.roles` — the CPQ `_require_admin` precedent); missing/invalid → 401, non-admin → 403, both TMF-shaped, no state change | Contract declares top-level `security: cognitoBearer`; the 4 vendor operations override with `apiKeyHeader` — the fail-safe direction for future operations |
| simulator → hub callback receiver (`POST {callbackUrl}` = hub `/callbacks/{systemId}`) | HMAC-SHA256 over `"<X-Galaxy-Timestamp>.<raw body>"`, epoch-seconds timestamp, per-system registry callback secret | — | Exactly like a real system would; the hub's delivered receiver verifies (±300 s window, `hmac.compare_digest`, correlation state machine) |
| callback-lane SQS (fast lane) + Scheduler `rate(1 min)` (backstop) → dispatcher | **IAM-only** — `sqs:SendMessage` scoped to the router role on its own queue; Scheduler invoke role → dispatcher only | none on the message (carries `{workId}` only — the dispatcher re-reads all state from DynamoDB; no attacker-controlled URL or body in the message) | Same accepted trust shape as the m-0329 queue precedent |
| router/dispatcher/seed → Cognito JWKS / Secrets Manager | AWS-internal | scoped `GetSecretValue` (router: api-key only; dispatcher: callback-hmac only) | Split-secret topology (TM-IS-01 precedent, tightened) |
| CFN Provider → SeedFunction | CloudFormation service invocation | no HTTP surface; IAM `GetItem`+`PutItem` only (m-0227/RC-4) | Deploy-time get-or-create seed |

Out of scope for this change (seams noted): no UI, no agents/MCP tools (the two
contracts are the future tool surface — §13), no durable executions, no PATCH
surface (no mass-assignment vector), no customer-scoped reads, no hub events in
either direction.

## 3. STRIDE table

Likelihood/impact: L = low, M = medium, H = high (showcase deployment, dev
environment, synthetic data only). "Design covers" = the design specifies the
mitigation (design.md ref); verified-in-build is recorded in
`factory/review-security.md`.

| # | Threat (STRIDE) | Affected element | L/I | Required mitigation | Design covers |
|---|---|---|---|---|---|
| T-1 | **S** — Unauthorized control-plane operation: a non-admin (or unauthenticated) caller switches scenarios, resets state, seeds, rewrites config or reads work history | `/_sim/<sys>/*` control API | M/H | Handler-side Cognito JWT (`galaxy_common.auth`: RS256/JWKS, `iss`, `token_use=access`, audience) + fail-closed per-operation `admin` role check (CPQ `_require_admin` precedent — no Cedar, no new role); 401/403 TMF-shaped with **no state change** (spec scenarios); contract's top-level `security: cognitoBearer` means control ops inherit the JWT scheme | Yes — D7, §15, §1; spec "control APIs are admin-protected" |
| T-2 | **S** — Route confusion / fall-through between the two auth regimes on one HTTP API (a `/v1/...` request reaching a control handler, or a control path reached without the gate — e.g. via prefix tricks, encoding or normalization) | router dispatch (single proxy route, two surfaces) | M/H | Disjoint path prefixes (`/v1/*` vs `/_sim/<sys>/*`); the CPQ D15/TM-CPQ-04 precedent (the two surfaces are **independent** — a request never falls through to the other's gate); the gate is per-operation, not per-prefix. **Review checkpoint:** the conformance suite's auth matrix (hook 9) must cover **all 13 operations** (not a sample) plus path-normalization/encoding probes | Yes — D7, §18 hook 9 (extended to all operations at review) |
| T-3 | **S** — Callback spoofing: a forged completion/failure callback to the hub's public `/callbacks/{systemId}` faking fulfillment completion (resolving a durable wait with a fabricated result) | dispatcher → hub receiver | M/**H** | Per-system HMAC-SHA256 over `"<epochSeconds>.<raw body>"` with the registry entry's callback secret; the secret is readable **only** by the dispatcher role (split-secret: the router never signs, the dispatcher never verifies `X-Api-Key`, neither reads any receiver secret); the hub's delivered receiver does constant-time compare against the entry's `secretArn` and rejects missing/malformed headers, mismatch and stale timestamps with 401, no state change. Forgery requires exfiltrating the per-system secret from Secrets Manager — bounded by the split least-privilege IAM | Yes — §5, §15; `receiver.py` delivered |
| T-4 | **T** — Callback replay: a captured valid callback re-sent (in or after the window) to double-resolve or re-trigger a wait | hub receiver, correlation store | L/M | Delivered receiver: ±300 s replay window (`abs(now − ts) > 300` → 401; epoch-`int()` parse — the m-1074 lesson, and the design pins epoch seconds, never ISO); inside the window the correlation state machine neutralizes replay: `pending` → completed **exactly once**, `completed` → `200 duplicate` no-op, unknown/late → `202` stored-for-audit; `ADOPT_AUDIT` closes the early/late race both directions. The simulator's own conditional delivery mark makes lane-overlap double-POSTs no-ops | Yes — §5.4, §2 guard 2; receiver delivered |
| T-5 | **T** — Early/non-terminal callback delivery: a fast-lane message surfacing before `callbackDueAt` (queue injection, visibility-timeout anomaly, SQS delay violation) delivering a non-terminal status that the receiver's responseMapping might accept, completing a wait with a wrong result | dispatcher delivery path | L/M | Design guarantees: `callbackDueAt ≥ terminalAt` invariant (delay ≥ 0); the fast lane enqueues only when `0 < due − now ≤ 900 s` with `DelaySeconds = ceil(...)`; the backstop scans **due-only** (GSI2 `GSI2SK < now`); the dispatcher materializes status at delivery time. Residual: the delivery path does not explicitly re-check `now ≥ callbackDueAtMs` before POSTing — **minor hardening note M-1** (queue is IAM-scoped to the router role; injection requires that grant; the check is ~3 lines) | Partial — M-1 recorded (not blocking) |
| T-6 | **S** — SSRF via the admin-configurable `callbackUrl`: directing the simulator's signed POSTs at an arbitrary host (private ranges, IMDS `169.254.169.254`, internal services) | dispatcher outbound; `PUT /config` | M/**H** | The delivered `url_guard` pattern at config-write **and at every send** (fail closed): https-only; IP literals **and every resolved address** in 127.0.0.0/8, 10/8, 172.16/12, 192.168/16, 169.254/16 (IMDS), fc00::/7, ::1, fe80::/10 rejected — Python's `is_private` additionally catches IPv4-mapped `::ffff:x` forms (verified against the delivered guard's `_is_blocked`); resolution failure rejects (fail closed); redirects not followed (3xx surfaces as an error); send-time guard failure aborts the send, logs, and leaves the work `scheduled`. Config write with a bad URL → TMF 400, previous config kept. Residuals recorded as M-4 (DNS TOCTOU bounded by the admin-only surface — TM-CPQ-01 precedent; CGNAT 100.64.0.0/10 not blocked — consistent with the delivered CPQ/NRM precedent) | Yes — §15, Risks; delivered guard pattern |
| T-7 | **S** — SSRF via the registry `baseUrl` (the hub's invoke/poll leg at the simulator's URL) | integration-hub outbound | M/M | **Delivered hub behavior, out of this change's scope:** the hub's SSRF guard covers registry-resolved targets, re-checks on every DNS resolution, and in `live` mode allows only registered hosts. The simulators introduce no new hub-side outbound path | Yes (delivered) — §12, §15 |
| T-8 | **I** — Secret leakage: the api-key or callback-hmac value in code, env files, logs, records, callback payloads, control-API responses or the repo | all functions | M/**H** | Secrets Manager ARNs only (env vars); values generated random (64-char `generateSecretString` — verified in the precedent stacks, never a known constant); split-role reads (router: api-key only; dispatcher: callback-hmac only; seed: no secret access); `assert_no_secrets` over callback payloads, control-API responses, work records and log lines (test hook 10); **no SM ARNs in payloads/records** (m-0349 — ARNs live in env vars only); `GET /config` returns config fields only (no secret material); rotation is a secret update only; secrets grep clean at review | Yes — §9, §15, §16; hook 10 |
| T-9 | **T** — Tampering with work state or outcome integrity: skipping transitions, double-accepting, resurrecting cancelled work, injecting executable scenario content | store, scenario engine | L/H | Conditional writes as the concurrency control: accept = `TransactWriteItems` with conditional `IDEM#` put (one winner per key; loser replays the stored original); delivery mark guarded by `callbackState = scheduled`; cancellation guarded by `attribute_not_exists(cancelledAt)` (settled work → 409 **before** any write); materialization is a pure function of the persisted plan (never skips a state); scenario scripts and work-type definitions are validated **data, never executable input** (no `eval`/`exec`/JSONata inside the simulators — mappings live in the hub); the only randomness is the `frac` sha256 derivation (no `random` module) | Yes — §2 guards, §3, §6, §15 |
| T-10 | **D** — Denial of service on the vendor/control edge: unbounded submissions, `timeout`-hold concurrency exhaustion, oversized scans | API GW, router, store | M/M | Stage throttle rate 100 / burst 50; `latencyMs` and `timeoutHoldMs` bounded ≤ 25 s (the API GW HTTP API's 29 s integration limit; router Lambda budget 120 s); `failureRate` ≤ 100; TTL 30 d + reset bounds the tables (≤ 10 000 records); `X-Total-Count` full-match scan bounded at demo scale; the auth/validation gates write nothing (gate order: 401 → no record; 400 → no work item). Residual **M-3**: no per-API-key rate limit beyond the stage throttle and no reserved-concurrency cap on the router (a key holder can occupy invocations with `timeout`-scenario holds — but the scenario is admin-selected; dev/demo account) | Partial — M-3 recorded (not blocking) |
| T-11 | **E** — Privilege escalation across functions or across the two simulators | IAM roles, stacks | M/H | Per-function least privilege: router (own table + api-key secret only + `sqs:SendMessage` on its own queue), dispatcher (own table read/update — no Put/Scan/Delete — + callback-hmac secret only + ESM receive on its own queue), SeedFunction (`GetItem`+`PutItem` only), Scheduler invoke role (dispatcher only); one parameterized stack class instantiated twice — no cross-stack or cross-system grants; no M2M client, no `events:PutEvents`, no DSQL/VP; `cdk-nag` clean with documented acks (APIG4 handler-side auth, DDB3, SMG4 ×2, IAM4, IAM5, SQS4) | Yes — §9 IAM table |
| T-12 | **R** — Repudiation: who reset/reconfigured a simulator, or which admin switched a scenario mid-demo | control API, records | L/M | Work records carry refs, scenario-at-call, status, timestamps and correlation ids; delivery results recorded per attempt. Residual **M-2**: control-plane operations do not record the calling admin's identity (CloudWatch retains it; demo-only surface; the CPQ/NRM precedents are the same) | Partial — M-2 recorded (not blocking) |
| T-13 | **T** — Idempotency-key abuse: cross-operation key reuse, key poisoning by failed calls, concurrent duplicate accepts | vendor API, `IDEM#`/`FAILSEEN#` | L/M | Key reused across operations (accept vs cancellation) → vendor 400; **failed** commands do not consume the key (the 400/503/`FAILSEEN#` paths write no `IDEM#`); the `failureRate` overlay keys on the call counter, not the key, so a rejected call never poisons it (m-1588 LLD-4); concurrent same-key accepts resolve through the conditional transaction (one winner, loser replays the original) | Yes — §1, §2, §3 |
| T-14 | **S** — Vendor API abuse: unbounded work creation, unknown work types, malformed bodies, reference enumeration | vendor work API | M/L | `X-Api-Key` verified **first** (401 writes nothing); closed Pydantic boundary models (missing `siteRef` etc. → 400 naming the field, **no work item created**); closed `WORKTYPE#` catalog (unknown `workType` → 400); `relatedWorkRef` must resolve; deterministic `workId` (48-bit sha256 truncation — collision negligible at demo scale, conditional writes guard it); all data synthetic, so enumeration impact is nil | Yes — §3 gate order, §6, §15 |
| T-15 | **E** — Simulator becomes a production path or poisons real flows | registry, deployment | L/H | Registry `mode: simulator`; dev-only deployment; the simulators emit and consume **no** hub events (spec scenario); they hold no platform state and share no table with any component; the live swap is a registry config change (delivered hub behavior); `cdk destroy` removes everything | Yes — D10, §12 |
| T-16 | **T** — Prompt injection through tool outputs/documents; agent tool overreach | none in this change | — | No agents, no MCP tools, no UI (proposal Out of scope). Seam recorded: the two contracts are the future MCP tool surface and a future integration-onboarding agent would drive the control API — when that lands, control-API responses must be treated as untrusted and side-effecting tools permission-gated through `identity-access` | N/A — seam recorded |
| T-17 | **I** — Information disclosure through history/listing/config reads | control API | L/L | Admin-gated (T-1); `fields=` allow-lists reject unknown attributes (TMF 400) and never drop identity fields (TEST-CPQ-1 lesson); the exposed fields (idempotency keys, correlation ids, refs, delivery results) are non-sensitive; `callbackUrl` (the hub receiver's public URL) is admin-visible only | Yes — §1, §8 |
| T-18 | **T** — Determinism predictability: the seed and outcome pattern are derivable from public inputs (`workId = sha256(seed\|orderItemRef\|siteRef\|workType\|idempotencyKey)[:12]` allows offline seed recovery for a key holder who knows the refs) | scenario engine | L/L | **By design** — the spec requires deterministic replay under a fixed seed; the impact is limited to predicting synthetic demo outcomes (which sites fail). No real-data or money impact. Recorded as an accepted residual, not a defect | Yes (by design) — §3, §6 |

## 4. Galaxy-specific checks (§8.6)

| Check | Result |
|---|---|
| **SSRF via registry URLs** (allowlist; block private, link-local, metadata ranges) | The simulator's only caller-influenced outbound target is `callbackUrl` — guarded by the delivered `url_guard` at config-write **and every send** (https-only; 127/8, 10/8, 172.16/12, 192.168/16, 169.254/16 IMDS, fc00::/7, ::1, fe80::/10 blocked on literals and every resolved address; Python `is_private` also catches IPv4-mapped `::ffff:x` — verified; fail closed on resolution failure; redirects not followed). The hub's registry-`baseUrl` leg is covered by the delivered hub SSRF guard (re-check per resolution; registered-hosts-only in `live` mode). Residuals: DNS TOCTOU bounded by the admin-only surface (TM-CPQ-01 precedent) and CGNAT 100.64.0.0/10 not blocked (consistent with the delivered CPQ/NRM precedent) — recorded M-4 |
| **Callback spoofing** (HMAC or OAuth, replay protection) | HMAC-SHA256 over `"<epochSeconds>.<raw body>"` with the per-system registry callback secret; the hub's delivered receiver: `int()` epoch parse (m-1074), ±300 s window, `hmac.compare_digest`, 401 on any rejection with no state change; replay inside the window neutralized by the correlation state machine (completed → `200 duplicate`; unknown/late → `202` stored); the simulator's conditional delivery mark makes lane overlap a no-op. Secret scoped per system, readable only by the dispatcher role, never in payloads/records/logs (T-3/T-4) |
| **IDOR** (a PM sees only assigned customers, enforced by Verified Permissions) | N/A in this change — no customer-scoped reads; all simulator data is synthetic demo data; no Cedar policies (the control gate is the delivered `admin` role, handler-side). Recorded as a revisit point only if simulator state ever feeds a customer-facing surface (it must not — HLD › Data ownership) |
| **Prompt injection through tool outputs/documents; agent tool overreach** | N/A — no agents, no MCP tools, no UI in this change. Seam recorded (T-16): the contracts are the future tool surface; a future onboarding agent driving the control API must treat responses as untrusted and gate side-effecting tools through `identity-access` |
| **Secrets in durable step results, logs or events** | No durable executions and no events in this change; `assert_no_secrets` over callback payloads, control-API responses, work records and log lines (hook 10); no SM ARNs in payloads (m-0349); `X-Correlation-Id` invalid values substituted, never echoed (log-injection safe); secrets grep clean at review (T-8) |
| **Mass assignment in TMF PATCH** | No PATCH surface in this change; `PUT /config` is a **closed body** (unknown keys — including the read-only counters — → 400; merge semantics, all-or-nothing validation, previous config kept on invalid); vendor bodies are closed Pydantic models with `additionalProperties: false` in the contracts (Schemathesis exercises it) |
| **DLQ replay safety (idempotency)** | The dispatcher never raises on delivery failure (records instead), so the DLQ is a defect channel, not a retry channel; a DLQ redrive re-runs the same delivery path: the conditional delivery mark (`callbackState = scheduled`) and the hub's correlation idempotency make a replay a no-op — no double completion; retry ownership stays single-layered (backstop retries delivery; §2.4) |

## 5. §7 / §5 compliance check

- **Region:** every resource `us-east-2`; no cross-Region feature; no us-east-1 resources (no CloudFront in this change). ✔
- **No VPC/NAT;** SQS, HTTPS targets, Secrets Manager and Cognito reached without a VPC. ✔
- **No banned services:** no MQ/MSK/Kinesis/Neptune/MemoryDB/ElastiCache, no Lambda@Edge, no StackSets, no always-on compute. ✔
- **Scale-to-zero / idle cost ≈ $0:** usage-based Lambda, API GW HTTP, DynamoDB on-demand, SQS, Scheduler; the two `rate(1 minute)` rules ≈ 43 200 invocations/month each — inside EventBridge Scheduler's 14 M-free tier; the 4 Secrets Manager secrets (~$1.60/month) are the accepted ADR-0003 category (NRM precedent). `cdk destroy` removes everything (secrets explicitly per the teardown runbook). ✔
- **IAM:** service/execution roles only, least privilege per function, no IAM users, `cdk-nag` clean with documented acks. ✔
- **Tagging:** `project=galaxy`, `env=dev`, `component=<cosmos-simulator|oso-simulator>`. ✔

## 6. Residuals and minor notes (recorded — not blocking, no CHANGES_REQUESTED)

1. **M-1 (hardening, T-5):** pin in the build that the dispatcher's delivery path
   re-checks `now ≥ callbackDueAtMs` (and materializes a terminal status) before
   POSTing, so an early-surfacing fast-lane message can never deliver a
   non-terminal callback even if SQS delay semantics were violated or a message
   were injected. The design's lane guarantees hold under the stated IAM model
   (queue scoped to the router role), so this is defense-in-depth, not a missing
   mitigation — but it is ~3 lines and removes the dependency. Owner:
   backend-developer at build; verified in `review-security.md`.
2. **M-2 (repudiation, T-12):** control-plane operations (reset, config PUT,
   seed) do not record the calling admin's identity on the simulator's own
   records; CloudWatch retains it. Consistent with the CPQ/NRM precedents;
   demo-only surface. Revisit if a Studio UI lands on the control APIs.
3. **M-3 (DoS, T-10):** no per-API-key rate limit beyond the stage throttle
   (100/50) and no reserved-concurrency cap on the router Lambda — a key holder
   can occupy invocations with `timeout`-scenario holds (≤ 25 s each), but the
   scenario and the hold bound are admin-selected. Dev/demo account; accepted.
4. **M-4 (SSRF residuals, T-6):** DNS TOCTOU between guard resolution and
   connect (bounded by the admin-only surface; the hub-side guard re-checks per
   resolution) and CGNAT 100.64.0.0/10 not in the blocked list — both consistent
   with the delivered CPQ/NRM `url_guard` precedent; `fulfillment-core` ships
   **one shared copy**, so any future guard fix lands in both simulators at once.
5. **M-5 (scale note, not security):** GSI1 (`RECORDS`) and GSI2 (`CALLBACKS`)
   use constant partition keys — a hot partition at scale; bounded at demo scale
   (≤ 10 000 records, TTL 30 d). Recorded for the NFR, no action.
6. **Deterministic-id predictability (T-18):** accepted by design (the spec
   requires deterministic replay); synthetic data only.

## 7. Verdict

**PASS.** Every required mitigation for the weighted surfaces is present in the
design and consistent with delivered, verified precedents:

- **Callback-signing integrity (T-3/T-4/T-5):** per-system HMAC secret,
  epoch-seconds canonical string matching the hub receiver's delivered
  `int()`-parse contract, ±300 s replay window, constant-time compare,
  correlation-state-machine exactly-once resolution, split-secret IAM. No
  forgery or replay path exists without exfiltrating the per-system secret from
  Secrets Manager.
- **Control-API authorization (T-1/T-2/T-17):** handler-side Cognito JWT +
  fail-closed per-operation `admin` gate (delivered pattern), TMF-shaped
  401/403 with no state change, closed config body, `fields=` allow-lists.
- **SSRF (T-6/T-7):** `url_guard` at write and every send, fail closed, no
  redirects; the hub leg is covered by the delivered hub guard.
- **Vendor API (T-13/T-14), secrets (T-8), IAM (T-11), §7 compliance (§5):**
  covered as tabulated.

No blocker or major issue → no CHANGES_REQUESTED. The six minor notes above are
recorded for the build (`tasks.md`/developer) and will be re-checked in
`factory/review-security.md`; M-1 is the one worth acting on during build.

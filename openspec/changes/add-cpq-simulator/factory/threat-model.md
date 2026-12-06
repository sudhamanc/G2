# Threat model: add-cpq-simulator

Mode: `threat-model` (post-LLD). Inputs: `proposal.md`, `design.md` (HLD D1–D10 +
LLD §1–§10), `specs/simulators/spec.md` (8 ADDED requirements, 27 scenarios),
`contracts/openapi/simulators/cpq.yaml` (Redocly-clean, 11 operations),
`docs/adr/0008-simulator-deployment-and-run-state.md`, AGENTS.md §2.3/§7/§8.6
(binding). Precedents: the archived product-catalog and service-catalog threat
models (inherited `galaxy_common.auth` / `tmf_handler` / `IdempotencyGateway`
closures). Board: **m-0170** (technical-designer's LLD decision record) flags
three items for this reviewer — the handler-side admin gate (item 5), the
budget-guard/gateway-30 s caveat (item 4) and the SSRF guard without an
allow-list (item 9); all three are answered in-thread and addressed below
(TM-CPQ-04, TM-CPQ-05, TM-CPQ-01).

## 1. Assets and data classification

| Asset | Classification | Where it lives | Notes |
|---|---|---|---|
| Run configuration (`CONFIG#current`: scenario, seed, latency, failure rate, retry policy, `targetUrl`, channel) | Operational config; **integrity-critical** (the target URL is the SSRF-shaped surface) | DynamoDB `cpq-simulator-state`, single item | Admin-writable only; every write validated, invalid → 400 with previous config kept (atomic `UpdateExpression`, never touches `submissionCounter`) |
| Order templates + scenario scripts (`TEMPLATE#<id>`, `SCENARIO#<name>`) | Synthetic demo data — **no PII, no customer data, no secrets by rule** | Same table; seeded at deploy (get-or-create, never overwritten) | **Read-only through the API in this change** (no template/scenario write surface) — the seeded-data trust boundary holds by construction |
| Submission records (`SUBMISSION#<id>`: request payload, response status/body, attempt log) | Synthetic demo data; operational | Same table, TTL 30 days | The recorded request payload is the built template (synthetic); the recorded response body is the target's TMF-shaped reply. **The M2M secret and token are never recorded** (design › Security) |
| M2M client secret (`galaxy/dev/cpq-simulator/m2m-client-secret`) | Secret | **Secrets Manager only** (written by the delivered provisioner, ADR-0004: straight to Secrets Manager, only the client id returned to CFN) | Read at submission time; IAM `GetSecretValue` scoped to the secret path; never in code, config, records, logs or responses |
| M2M access token (client-credentials) | Bearer credential | In-memory per warm environment, 55-min cache | Never stored, never logged, never returned |
| Cognito pool, `admin` role, `cognito:groups` claim | Access-control data (integrity-critical) | Delivered identity-access; consumed as-is | The control-API gate; role revocation window ≤ 60 min (inherited) |
| Stub orders + idempotency records (`stub-orders`) | Synthetic test data | DynamoDB `stub-orders`, TTL 30 days | Test fixture, retired when change 4 lands |
| `events:PutEvents` grant (`event-bus/*`, account+region) | IAM surface | Simulator function role | The one wildcard; documented `cdk-nag` suppression (TM-CPQ-06) |

No durable executions in this change, so "secrets in step results" is N/A;
secrets in logs are covered by Powertools redaction + `assert_no_secrets`
(design › Security) and the provisioner's delivered `secrets_guard`.

## 2. Trust boundaries and entry points

| Boundary / entry point | Exposure | Controls |
|---|---|---|
| Internet → `galaxy-dev-cpq-simulator` HTTP API (`/_sim/cpq/<proxy+>`) | Public | **Handler-side** Cognito JWT (RS256, cached JWKS, `token_use=access`, audience = the PKCE web client — delivered `galaxy_common.auth`, required-by-default pattern); missing/invalid → 401 TMF `Error`; stage throttle 100 rps / 50 burst |
| Caller → every control route (config, scenario, submissions, history, reset, seed) | Public | Handler-side `"admin" in caller.roles` gate (delivered `demo.py` precedent; D7 / m-0163 / ADR-0008 — **no Cedar call, recorded deviation TM-CPQ-04**); non-admin → 403, no state change; M2M clients get `roles=()` and a different audience → rejected at 401/403 |
| Simulator Lambda → order-intake **target** (sync REST) | Outbound HTTPS to **admin-configurable** URL | `url_guard.py`: https-only; blocked private/loopback/link-local/unique-local/metadata ranges on IP literals **and** on every resolved address; re-checked on every config write **and** every submission (design §8); dedicated M2M Bearer (D8) |
| Simulator Lambda → async channel (SQS `SendMessage` / EventBridge `PutEvents`) | Outbound, admin-configurable target | SDK-mediated (no raw HTTP to the configured value); `sqs:SendMessage` IAM grant is **scoped by the stub stack to the stub queue** (cross-stack grant, not a wildcard) — a repointed queue is IAM-denied; bus ARN is not a URL (TM-CPQ-02) |
| Simulator Lambda → Cognito JWKS / Secrets Manager / token endpoint | AWS-internal | Fixed stack config, never request-derived; least-privilege IAM per function (design §6b) |
| Custom resource `Custom::GalaxyCpqSimulatorSeed` | CFN-invoked | Get-or-create by `pk`, idempotent, never overwrites operator config; IAM: DynamoDB CRUD on the state table only |
| Internet → `galaxy-dev-order-intake-stub` (`/tmf-api/productOrderingManagement/v5/<proxy+>`) | Public, test-scoped | M2M Bearer, RS256/JWKS, audience = the simulator's dedicated client id (stub `AuthConfig`); unauthenticated → 401; retired when change 4 lands |
| Future: integration-onboarding agent / MCP tools via AgentCore Gateway (change 7) | — (seam only) | The contract doubles as the tool surface; forward obligation recorded (T-13) |

Not applicable to this change: inbound callback/webhook endpoints (the CPQ
simulator is a pure client — it receives no callbacks; that pattern arrives
with the fulfillment simulators, change 8); hub/listener registration (the
simulator emits and consumes no events, D10); UIs and `localStorage` (no
frontend); durable executions and DLQ redrive (none).

## 3. STRIDE table

| # | Threat | Element | S/T/R/I/D/E | Likelihood / Impact | Required mitigation | Design covers? |
|---|---|---|---|---|---|---|
| T-1 | Forged/tampered token accepted on the control API | `galaxy_common.auth` (reused) | S | Low / High | RS256 pinning, `iss`/`exp`/`nbf`/`iat`, `token_use=access`, audience check, deterministic principal-kind rule (`sub == client_id` ⇒ Client) — all closed in the identity-access threat model and inherited as-is (verified in `packages/py-common/src/galaxy_common/auth.py`) | Yes (delivered helper) |
| T-2 | M2M client token used on the control API (or user token classified as Client) | Auth config + role gate | E | Low / High | Control-API audience = the PKCE web client only (M2M tokens fail `aud` → 401 `InvalidAudience`); M2M principals get `roles=()` → 403 even if audience passed | Yes (design §6b env wiring; auth.py verified) |
| T-3 | Authenticated non-admin (e.g. customer PM) reaches control routes | Handler-side admin gate | E | Low / High | `"admin" in caller.roles` from the **verified** `cognito:groups` claim; missing claim → `roles=()` → 403 (fail closed); no state change on 401/403; spec scenarios pin both branches | Yes (D7) — deviation from §8.6's VP rule recorded as TM-CPQ-04 |
| T-4 | **SSRF via the admin-configurable `targetUrl`** — pointing the simulator at internal/metadata endpoints to read responses or reach the IMDS | `url_guard.py` + submission path | S | Low / High | https-only; reject IP literals and **every resolved address** in 127.0.0.0/8, 10/8, 172.16/12, 192.168/16, 169.254/16 (metadata), fc00::/7, ::1, fe80::/10; re-checked on every config write **and** every submission; stub and real target are public API Gateway URLs so no legitimate target is blocked | Yes (design §8) — residual hardening TM-CPQ-01 (redirects, DNS TOCTOU at connect time, fail-closed on resolution failure) |
| T-5 | SSRF/misdirection via the async channel target (`channel.target`) | Config validation + IAM | S | Low / Medium | The value is consumed by the AWS SDK (SQS `SendMessage` / `PutEvents`), never as a raw HTTP endpoint; `sqs:SendMessage` is IAM-granted **only on the stub queue** (cross-stack grant), so a repointed queue is denied; bus ARN is not a URL | Yes (design §5.3/§6c) — pattern-validation tightening TM-CPQ-02 |
| T-6 | M2M secret or token leaks via logs, submission records, responses or CFN state | m2m.py, record writes, provisioner | I/D | Low / High | Secret only in Secrets Manager (provisioner writes straight there, returns only the client id — delivered ADR-0004 asset); token fetched at call time, in-memory cache only, never stored/returned; `assert_no_secrets` on anything logged; records carry only the synthetic request and the target's TMF-shaped reply | Yes (design › Security; §9) |
| T-7 | **Mass assignment via `PUT /config`** — setting server-managed `submissionCounter` or identity fields, or injecting unknown keys | Contract + handler | T | Low / Medium | `SimulatorConfigUpdate` is `additionalProperties: false`; server-managed `submissionCounter` and identity fields rejected with 400 naming the key; atomic `UpdateExpression` sets only config fields (counter preserved); invalid values → 400 with previous config kept | Yes (contract + design §2a) |
| T-8 | **Template/trigger injection into the order document** — `{{externalId}}` / `{{relatedOrderId}}` substitution corrupting the ProductOrder structure, or an oversized/odd `relatedOrderId` flowing into the target payload | Order builder (§3.4) | T | Low / Medium | Substitution must operate on the **parsed object tree** (field values), never on serialized JSON text; `relatedOrderId`/`externalId`/`idempotencyKey` are Pydantic-validated strings at the boundary; the recorded/sent payload stays a valid TMF622 instance | Partial — design states the substitution but not the parsed-tree requirement; build requirement TM-CPQ-03 |
| T-9 | DoS: injected latency + retries occupy the request path; flood of control calls | Submission path, HTTP API | D | Low / Low | Budget guard rejects configs whose worst-case total exceeds 270 s; stage throttle 100/50; `limit` ≤ 1000, `offset` ≥ 0; record written before first attempt so history survives a gateway timeout | Yes (design §5, D3) — the 30 s gateway caveat is recorded as TM-CPQ-05 |
| T-10 | Unauthenticated abuse of the publicly deployed stub receiver | Stub API | E | Low / Medium | M2M Bearer required, audience pinned to the simulator's client id; unauthenticated → 401; test-scoped stack, retired when change 4 lands; the stub's permissive cancel (any order ref) is stub scope, not platform behavior | Yes (design §7) |
| T-11 | Cross-principal idempotency replay (caller B replays caller A's control key) | `IdempotencyGateway` (reused) | S/R | Low / Medium | Principal-scoped effective keys (delivered, product-catalog TM-11 closure inherited); `POST /submissions` requires the control `Idempotency-Key` (400 `MissingIdempotencyKey` otherwise) | Yes (delivered) |
| T-12 | Target response body recorded verbatim could echo sensitive data | Submission record | I | Low / Low | The target is the stub or a TMF-conformant order-intake endpoint; replies are TMF `Error`/`ProductOrder` shapes; recorded for demo diagnosis; no credential ever leaves the simulator in a header the target could echo into a body | Yes (accepted, recorded) |
| T-13 | Prompt injection / agent tool overreach via the future MCP seam | Seam (no agents in this change) | S | N/A now | No agents/MCP tools in this change. Forward obligation: when the integration-onboarding agent (change 7) drives this control API, submission history, target response bodies and template content are **untrusted tool output**; agent writes traverse the same admin-gated API, never direct table access | Yes (seam recorded; forward obligation) |
| T-14 | Role revocation/demotion not effective until token expiry | `cognito:groups` claim | E | Medium / Medium | Bounded by the 60-min access-token lifetime (inherited platform posture) | Yes (inherited, recorded) |
| T-15 | Orphaned M2M client + secret after teardown | Cognito client, Secrets Manager | I | Low / Low | Provisioner Delete is a no-op by design (ADR-0004); the teardown runbook removes client + secret explicitly (design › Migration Plan step 5) | Yes (recorded) |
| T-16 | Over-broad IAM: `events:PutEvents` on `event-bus/*` | Simulator function role | E | Low / Low | Account+region-scoped wildcard, needed because the bus ARN is runtime config; documented `cdk-nag` suppression; the SQS grant is queue-scoped by contrast | Yes (design §6b) — recorded as TM-CPQ-06 |
| T-17 | Destructive controls (reset/seed) misused | `POST /reset`, `POST /seed` | D | Low / Low | Admin-only like every route; reset is the designed behavior (clear history + reseed); seed is get-or-create and cannot wipe operator config | Yes (design §4) |

## 4. Galaxy-specific checks

- **SSRF via registry URLs:** covered, with recorded residuals. The
  admin-configurable `targetUrl` is the one caller-influenced outbound URL;
  `url_guard.py` (design §8) enforces https-only and blocks private,
  loopback, link-local, unique-local and metadata (`169.254.169.254`) ranges on
  IP literals and on every resolved address, re-checked on every config write
  and every submission. No host allow-list by default — **accepted**: the
  surface is admin-only, the legitimate targets (stub, change-4 endpoint) are
  public API Gateway URLs, and the range check satisfies §8.6's letter. The HLD
  offers an allow-list knob; not required for this change. Residual hardening
  (redirects, connect-time DNS TOCTOU, fail-closed on resolution failure) is
  finding **TM-CPQ-01** (minor, build-stage). Forward note: change 7's
  integration-hub guard is the platform-grade version; this local helper is the
  proportionate simulator-scale application of its spirit.
- **Callback spoofing:** N/A — the CPQ simulator receives no callbacks
  (design › Integration: "Callbacks — None"). The only inbound machine
  credential is the M2M token at the stub receiver, audience-pinned. Pass.
- **IDOR:** N/A in the classic sense — the control API is admin-only with no
  customer/PM scoping dimension; submission records are global simulator state,
  not per-customer data. The PM-sees-only-assigned-customers rule (VP) is
  untouched by this change. Pass.
- **Prompt injection / agent tool overreach:** N/A — no agents or MCP tools in
  this change. Seam recorded (T-13): the contract is kept strictly
  TMF630-conformant so it doubles as the future AgentCore Gateway tool schema;
  when the integration-onboarding agent lands, submission history, target
  response bodies and template/scenario content are untrusted tool output, and
  its writes must traverse the same admin-gated API.
- **Secrets in step results, logs or events:** no durable steps and no events in
  this change. The M2M secret lives only in Secrets Manager, is read at
  submission time, and is never written to a submission record, a log or a
  response; the token is fetched at call time and cached in memory only
  (55 min); `assert_no_secrets` applies to anything logged; the provisioner's
  delivered `secrets_guard` covers the custom-resource log/response paths. Pass.
- **Mass assignment in TMF PATCH:** closed — `PUT /config` uses a closed payload
  (`additionalProperties: false`), server-managed `submissionCounter` and
  identity fields are rejected with 400 naming the key, the write is an atomic
  `UpdateExpression` over the mutable fields only, and invalid values leave the
  previous config in effect. `SubmissionCreate`, `ScenarioSelection` and
  `ChannelConfig` are closed the same way. Pass.
- **DLQ replay safety (idempotency):** N/A (no DLQ in this change); the
  idempotency obligation is covered two ways: the control command's
  principal-scoped `Idempotency-Key` (delivered gateway) and the target-facing
  `externalId` + `Idempotency-Key` pair, stable across retries and reused under
  `repeat-last`, so a deduplicating target sees exactly one order. Pass.
- **Auth on every route (incl. publicly exposed simulators):** the control API
  is handler-side-auth required-by-default (delivered `tmf_handler` pattern);
  the publicly deployed stub receiver requires the audience-pinned M2M token;
  the seed custom resource is CFN-invoked with table-scoped IAM. Pass.
- **Least-privilege IAM:** per-function grants (design §6b/§6c): DynamoDB on the
  simulator's own tables only, `GetSecretValue` scoped to the secret path,
  `sqs:SendMessage` granted by the stub stack on the stub queue only (not a
  wildcard), the single documented `events:PutEvents` wildcard (TM-CPQ-06).
  `cdk-nag` clean is a build-stage verification item.

## 5. Findings

All findings are **minor**; none blocks the design. TM-CPQ-01 and TM-CPQ-03 are
build-stage requirements for `backend-developer`; TM-CPQ-02 is a design/contract
description tightening for `technical-designer`. Board: one message per finding,
addressed to the owner.

| Id | Severity | Area | Owner | Detail and fix guidance |
|---|---|---|---|---|
| TM-CPQ-01 | minor | SSRF guard residuals (redirects, DNS TOCTOU, resolution failure) | backend-developer | `design.md` §8's `url_guard.py` validates at config-write and submission time, but (1) the HTTP client resolves DNS again at connect time — a rebinding answer could land a private IP past the check; (2) the design does not state redirect behavior — if the HTTP client follows redirects, a (compromised or malicious) target could redirect the simulator's POST, which carries the M2M Bearer, to an arbitrary host; (3) a DNS resolution failure must fail closed (reject), which the design implies but does not state. **Fix (build):** disable redirect following on the target call (or re-validate every redirect target through the same guard); treat any resolution failure as a 400/rejection; optionally pin the validated IP for the connection. Record the residual rebinding window as accepted (admin-only surface, demo targets). |
| TM-CPQ-02 | minor | Async channel target validation is underspecified | technical-designer | `design.md` §5.3 validates `channel.target` as "a valid SQS queue URL / bus ARN" without stating the pattern. Make it explicit: `sqs` → `^https://sqs\.[a-z0-9-]+\.amazonaws\.com/\d{12}/[A-Za-z0-9._-]+$` (region-pinned to us-east-2 or the configured region); `eventbridge` → `^arn:aws:events:[a-z0-9-]+:\d{12}:event-bus/[A-Za-z0-9._-]+$`. The IAM queue-scoped grant is the real backstop (a repointed queue is denied), so this is fail-fast hygiene, not a boundary fix. Add to the contract's `ChannelConfig.target` description and the config-validation rule list. |
| TM-CPQ-03 | minor | Template placeholder substitution must be structural, not textual | backend-developer | `design.md` §3.4 substitutes `{{externalId}}` / `{{relatedOrderId}}` into the template document. If implemented as string substitution on serialized JSON, a trigger-supplied value containing quotes/braces could alter the document structure. **Fix (build):** substitute on the parsed object tree (set the field value), never on serialized text; bound `relatedOrderId`/`externalId`/`idempotencyKey` at the boundary (e.g. `^[A-Za-z0-9._-]{1,64}$` → 400 otherwise, matching the `X-Correlation-Id` convention); unit-test a hostile `relatedOrderId` (`"}`, nested JSON) and assert the built document stays a valid TMF622 instance. |

### Accepted risks (recorded, no action)

- **TM-CPQ-04 — the admin gate bypasses Verified Permissions** (handler-side
  `"admin" in caller.roles`, D7 / m-0163 / ADR-0008). A deliberate deviation
  from §8.6's "authorization goes through Verified Permissions", accepted
  because: the decision space is binary (admin or nobody) with no
  resource-level scoping; the gate reads the **verified** `cognito:groups`
  claim and fails closed; the delivered `demo.py` role-check precedent exists;
  and the analyst decision (m-0163) explicitly chose no new role/policy.
  Consequences recorded: no VP audit trail for control-API denials (401/403 are
  still traceable via correlation-id logs), and changes 7/8 simulators inherit
  the pattern — if the platform later wants VP-gated simulator controls, it is
  a one-call change per route. **Accepted; flagged to the factory as a visible
  §8.6 deviation, not a silent one.**
- **TM-CPQ-05 — budget guard (270 s) vs the API Gateway 30 s integration cap.**
  Configs whose worst-case total exceeds ~30 s return a gateway 504 while the
  Lambda completes; the submission record is written before the first attempt,
  so history survives and the outcome is retrievable (design › "Bounded-
  injection budget"). **Accepted** as a documented degradation: the demo
  configs (`slow` = 2 s, `downstream-error` with short backoffs) stay well
  under 30 s. Tightening the latency ceiling to 25 s for a clean TMF response
  on every config is a one-bound change and remains the solution-architect's
  call (m-0170 item 4) — not a security requirement.
- **TM-CPQ-06 — `events:PutEvents` on `event-bus/*`** (account+region-scoped):
  accepted, documented `cdk-nag` suppression; needed because the bus ARN is
  runtime config. The SQS grant is queue-scoped by contrast.
- **No host allow-list on `targetUrl`:** accepted (admin-only surface; range
  check satisfies §8.6; legitimate targets are public URLs). The allow-list
  knob stays available if a future change needs it.
- **Token revocation / role-removal window ≤ 60 min** (inherited platform
  posture).
- **Orphaned M2M client + secret after teardown:** runbook removes them
  explicitly (design › Migration Plan step 5).
- **Stub receiver is publicly deployed test infrastructure:** audience-pinned
  M2M auth, retired when change 4 lands; its permissive cancel is stub scope.

## 6. Verdict

**PASS.** Every mitigation AGENTS.md §8.6 requires for this change is present
in the design: authn on every route including the publicly exposed stub
receiver (T-1/T-2/T-3/T-10); the SSRF guard on the one caller-influenced
outbound URL, with blocked ranges and re-check on every write and submission
(T-4/T-5); secrets confined to Secrets Manager and never recorded, logged or
returned (T-6); closed payloads with server-managed fields rejected (T-7);
two-layer idempotency (T-11); bounded injection and throttling (T-9). The
handler-side admin gate (TM-CPQ-04) is a recorded, board-decided deviation from
§8.6's VP rule, accepted with the consequences listed. The three findings are
minor: two are build-stage implementation requirements for `backend-developer`
(TM-CPQ-01, TM-CPQ-03) and one is a design-description tightening for
`technical-designer` (TM-CPQ-02); none blocks the design or the plan stage.
`npx openspec validate add-cpq-simulator --strict` passes.

Build-stage verification items (for code review): `url_guard.py` unit tests
against every blocked range + a public host + resolution-failure fail-closed;
redirects disabled on the target call; the admin gate's 401/403 branches
against the deployed stack (integration design §10 already lists them);
`cdk-nag` clean on both new stacks; the determinism and idempotency tests per
design §10.
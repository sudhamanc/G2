# Threat model (FULL STRIDE) — add-model-registry

Mode: `threat-model` — **full model**, delivered post-build per the fast-track deferral
(the pre-build lean sketch this replaces carried the key threats T-1…T-12 and the R2/R3
build-verify obligations; every one of them is re-derived below and its build-verify
result is recorded in `factory/review-security.md`).

Inputs: `proposal.md`, `design.md` (D1–D12, R1–R5), `specs/model-registry/spec.md`,
`contracts/openapi/model-registry.yaml`, `contracts/asyncapi/model-registry.yaml`,
AGENTS.md §2.5 + §8.6, `galaxy-adk-agents` skill, and the delivered build
(`services/model-registry/`, `infra/lib/model-registry-stack.ts`).

Scope is the `model-registry` component only: an internal (no TMF number) admin API +
name-keyed resolution + bindings + connectivity test + hub events + audit. No inbound
callbacks, no durable executions, no MCP tools/agents/UI in this change (seams noted).

---

## 1. Assets and data classification

| Asset | Class | Where | Rule |
|---|---|---|---|
| **Credential value** (model API key) | **Top secret** | Secrets Manager ONLY (`galaxy-model-*`) | Registry stores/echoes/logs **never**; fetched only by the agent runtime (change 8) and, bounded, by the connectivity test (R2). |
| Secret **reference** (ARN/name) | Internal identifier | `model_registry_profile.secret_reference` | Safe to return/audit; a pointer, not a value. |
| Profile config (provider, baseUrl, modelId, authType, timeouts, maxTokens, fallback) | Internal config | DSQL + resolution response | Not PII, not a credential; exposed to any authenticated caller (R3). |
| Binding (agent → profile name) | Internal config | DSQL | No secret exposure on rebind. |
| Audit trail (actor, action, changed fields) | Integrity record | `model_registry_audit` | Records reference **identifiers**, never values; admin-readable only. |
| M2M publisher client secret | Secret | `galaxy/dev/model-registry/m2m-client-secret` | Used for hub publish only; never logged/cached/returned. |
| M2M access token | Short-lived credential | In-memory cache (55 min) | Cached per warm environment only; never logged. |
| Provider `baseUrl` | Admin-supplied URL | profile record | **SSRF target** for the connectivity test (D12). |
| Correlation id | Trace identifier | HTTP, events, audit | Propagated end to end (T-11); never carries a secret. |

No customer PII and no order data in this component. No durable step results exist
(no durable executions), so "secrets in step results" is N/A here — but the connectivity
test is the one value-touching path and is treated as if it were (R2).

## 2. Trust boundaries and entry points

| Boundary | Exposure | Controls |
|---|---|---|
| Admin (Studio user JWT) → mutations, test, audit read | Public HTTP API | Cognito JWT + fail-closed Cedar (`manageModelProfile`, `manageAgentModelBinding`, `testModelProfile`, `readModelRegistryAudit`); `Idempotency-Key` on commands. |
| Agent runtime (client/M2M JWT) → reads + **resolution** | Public HTTP API | Cognito JWT + Cedar `readModelRegistry` (any authenticated `User`/`Client`) — **R3**. |
| Registry → Secrets Manager | AWS-internal | `DescribeSecret` at resolution (existence only); `GetSecretValue` **only** for the connectivity test (R2) and the M2M token exchange; IAM scoped to `galaxy-model-*` + the m2m path. |
| Registry → provider `baseUrl` | Outbound HTTPS | Connectivity test only; **SSRF-guarded** (D12), bounded (≤ 10 s, one attempt, no customer data). |
| Registry → Cognito token endpoint | Outbound HTTPS | M2M client-credentials exchange; endpoint from stack output, not admin input. |
| Registry → hub publish | Outbound HTTPS | M2M bearer token bound to `sourceComponent == "model-registry"`; no `events:PutEvents` IAM grant. |
| Hub events → listeners (runtime cache, Studio) | Event bus | Envelope guarded by `assert_no_secrets` before the outbox row is written; consumers dedupe on `eventId`. |

Not applicable: inbound callbacks/webhooks (none); agents/MCP (seams for changes 8/12 —
forward note: side-effecting tools need an explicit confirmation turn + a Verified
Permissions check for the user); UIs (change 15).

## 3. STRIDE analysis

Likelihood/impact are for this component's threat surface (internal admin API, no
customer data). "Design coverage" cites where the design addresses the threat.

### Spoofing

| ID | Threat | Affected element | L / I | Required mitigation | Design coverage |
|---|---|---|---|---|---|
| S-1 | Forged/tampered/expired JWT reaches a handler | All 16 routes | M / H | Handler-side RS256/JWKS verification (`tmf_handler(auth=AuthConfig)`, required-by-default — a handler can never silently become anonymous); missing/expired/tampered → TMF 401. | Yes — design §9/§12; `handler.py` TM-02 (auth required at construction). |
| S-2 | Impersonation of the model-registry publisher on the hub | Hub publish leg | L / M | Dedicated M2M client bound by Cedar to `sourceComponent == "model-registry"`; secret only in Secrets Manager; token exchanged per client-credentials grant. | Yes — D9, ADR-0003/0004; `modelRegistryPublishBinding` Cedar policy. |
| S-3 | Spoofed callback/webhook | — | — | N/A — no inbound callbacks. | Yes — design §10 ("Callback authentication: none"). |
| S-4 | Non-admin posing as admin for mutations/test/audit | Admin actions | M / H | Cedar `adminFullAccess` blanket (user + `admin` role); a Client gets no permit → 403; fail closed. | Yes — D11. |

### Tampering

| ID | Threat | Affected element | L / I | Required mitigation | Design coverage |
|---|---|---|---|---|---|
| T-5 | Mass assignment / immutable-field drift in TMF PATCH (`name`, `state`, `agent`) | PATCH routes | M / M | `name`/`state` immutable through profile PATCH; `agent` immutable on binding PATCH; state changes only via activate/deactivate; closed payloads (`additionalProperties: false` in contract + `extra="forbid"` in pydantic + explicit domain rule). | Yes — D8, §4. |
| T-8 | Fallback cycle / non-terminating walk | `fallbackProfileName` | L / M | Create/patch walks the chain with a visited set; self-reference and cycles rejected `400` naming the cycle; nonexistent fallback `400`; walk terminates. | Yes — D6, §4. |
| T-4 | SSRF via provider `baseUrl` in the connectivity test | Probe outbound call | L / H | Resolve host, reject private / link-local / loopback / metadata (`169.254.x`) / reserved / multicast / unspecified + 6to4 + IPv4-mapped **before** connecting; https-only, no userinfo, port 443 only; one attempt, no redirects, TLS verification. | Yes — D12, §5. **Build-verify note:** the delivered transport validates all resolved IPs pre-connect but re-resolves at connect time (see review-security SEC-01, minor). |
| T-13 | SQL injection via filters/patches/paths | Repository | L / H | Parameterized SQL only (`%s`); SET/WHERE fragments built from static column maps, never user input; `fields=` is a post-query projection that never reaches SQL. | Yes — §2, §8.4. |
| T-14 | Audit/event tampering or forgery | `model_registry_audit`, outbox | L / M | Audit + outbox written in the same DSQL transaction as the mutation (rolls back together); append-only by convention; actor from the verified caller, never from input. | Yes — D9/D10. |
| T-15 | Credential value smuggled into a stored record/response/log/event | All write surfaces | L / H | Secret-reference-only model (D3); closed payloads reject unknown fields; a submitted raw value is `400` and never stored/echoed; `assert_no_secrets` fail-closed on every outbox envelope and audit `changed_fields` before the row is written; `RedactionFilter` on every log record. | Yes — D3, T-1. |

### Repudiation

| ID | Threat | Affected element | L / I | Required mitigation | Design coverage |
|---|---|---|---|---|---|
| R-1 | Unattributed profile/binding mutation | Audit trail | M / M | Every mutation writes an audit row in-transaction: actor (user `sub` / M2M `client_id`), actor kind, action, target, changed fields (old/new stringified — reference identifiers only), correlation id, timestamp. | Yes — D10, §8. |
| R-2 | Correlation lost across HTTP → DSQL → events → audit | All legs | M / L | `X-Correlation-Id` request+response on every op (defensive substitution, never raw echo); `correlationid` on events; `correlation_id` on audit rows. | Yes — T-11, §7/§8. |

### Information disclosure

| ID | Threat | Affected element | L / I | Required mitigation | Design coverage |
|---|---|---|---|---|---|
| T-1 | Credential value leaks via record, response, log, error, audit or event | All surfaces | L / **Critical** | Secret-reference-only (D3); resolution returns the ARN, never a value (`DescribeSecret` existence only); probe value in-memory only, released after; `assert_no_secrets` + `RedactionFilter` fail-closed; error model has no field carrying exception text. | Yes — D3/D7, §3/§5. |
| T-2 (R2) | Connectivity test touches the value — the one path that fetches it | Probe | L / **Critical** | In-memory only, bounded (one attempt, ≤ 10 s, no customer data); never logged/persisted/returned; fixed reason set (`timeout`/`authenticationFailed`/`unreachable`/`providerError`/`secretReferenceMissing`) — provider error text never echoed; `GetSecretValue` IAM scoped to `galaxy-model-*` + the m2m path. | Yes — D7/D12, R2. Build-verify: confirmed in code + sentinel tests (review-security). |
| T-3 (R3) | Any-authenticated read/resolution exposes internal config | Reads + resolution | M / L | Resolution/read responses contain config identifiers + `secretReference` ARN only, never a value; admin-only mutations/test/audit stay Cedar-gated; fail closed (`503`). Narrowing option (resolution → runtime client only) recorded, not taken. | Yes — D11, R3. |
| T-6 | Secret in event/audit payload | Outbox + audit | L / H | `assert_no_secrets` guards the full envelope before the outbox row is written and the audit `changed_fields` before the row is written (fail-closed, poison-tested); a `secretReference` change records old/new reference identifiers only. | Yes — D9/D10, §7/§8. |
| T-16 | Audit trail readable by non-admins | Audit read API | M / M | `readModelRegistryAudit` admin-only; the gate runs **before** any query — a non-admin gets `403` and no records. | Yes — §8. |
| T-17 | Error messages / logs leak internals or secrets | Error model, logs | M / M | TMF `Error` schema; `message` never carries a secret or raw AWS error (Secrets Manager failures map to contained 409/503); handler logs method+path only, never body/headers/token. | Yes — §12, handler I-8. |
| T-18 | M2M client secret leaks via token-exchange error path | `m2m.py` | L / H | The request body carries the secret; the error path names only the exception type and never echoes the request; the secret is read at run time from Secrets Manager, never logged/cached/returned; only the exchanged token is cached (55 min, in memory). | Yes — ADR-0003/0004. |

### Denial of service

| ID | Threat | Affected element | L / I | Required mitigation | Design coverage |
|---|---|---|---|---|---|
| D-1 | Probe abuse (repeated connectivity tests) | `testModelProfile` | L / L | Admin-gated; bounded (one attempt, ≤ 10 s clamped); no `Idempotency-Key` needed (side-effect-free); stage throttle 100 rps / 50 burst. | Yes — D7, §11. |
| D-2 | Unbounded collection reads | list routes | L / L | `offset`/`limit` validated (limit 1–1000, no silent clamping); `fields=` allow-list. | Yes — §1. |
| D-3 | Resolution latency from per-call `DescribeSecret` (R1) | Resolution | L / L | Runtime caches the resolved configuration (change 8); `DescribeSecret` is fast/cheap; contained failure modes. | Yes — R1. |
| D-4 | Policy-service outage blocks everything | All gated ops | L / L | Fail closed (`503 PolicyServiceUnavailable`) — availability cost accepted over fail-open; one VP call, ~3 s timeout, no retry. | Yes — D11, policy.py. |
| D-5 | Hub publish failure stalls mutations | Events | L / L | Publication is post-commit and failure-absorbed (metric + sweeper republish); the mutation is unaffected. | Yes — D9, §7. |

### Elevation of privilege

| ID | Threat | Affected element | L / I | Required mitigation | Design coverage |
|---|---|---|---|---|---|
| T-7 | Authz bypass / fail-open | All gated ops | L / H | Cedar fail closed: allow only on explicit `ALLOW`; deny → `403`; VP unavailable → `503`, never allow; deny/503 audited; audit-write failure keeps the request denied (TM-05). Non-admin mutation/test → `403` **before any side effect** (no provider call, no write). | Yes — D11, policy.py. |
| T-9 | IAM over-grant on the function role | Infra | L / H | `GetSecretValue`/`DescribeSecret` scoped to `galaxy-model-*` + the m2m path (no wildcard secret access); **no** `events:PutEvents` (HTTP publish); no S3/SQS/DynamoDB/cognito-idp; `dsql` on the cluster ARN; VP `IsAuthorized` on the store's actual ARN; `cdk-nag` clean. | Yes — §10. Verified in `cdk synth` output (review-security). |
| T-10 | Hard-coded provider/model id in an agent | Agents (changes 8/12) | — / M | Out of scope here; the registry makes name-only config possible and rebindable. Forward note for `ai-agents` review: no agent config hard-codes provider/baseUrl/modelId. | Yes — seam recorded (§2.5, design › Agents and MCP). |
| T-12 | Replay / duplicate create | Create routes | L / L | Natural-key uniqueness (`name`, `agent`) → duplicate is `409` naming the existing record; `Idempotency-Key` required on commands; `UniqueViolation` not retried; aborted transaction never double-publishes (audit+outbox roll back together). | Yes — D4, §2. |

## 4. Galaxy-specific checks (§8.6)

- **SSRF via registry URLs:** covered — T-4 / D12 (guard before connect; https-only,
  port 443, all resolved IPs validated, 6to4/IPv4-mapped denied). Build-verify: guard
  runs before any socket connect and tests assert rejection pre-connect; the transport
  re-resolves at connect time instead of pinning the validated IP (minor, SEC-01).
- **Callback spoofing (HMAC/OAuth, replay):** N/A — no inbound callbacks; publish is
  M2M-token-bound to `sourceComponent == "model-registry"`.
- **IDOR (PM sees only assigned customers):** N/A — internal capability, no
  customer/PM-scoped data; reads are any-authenticated by design (R3) and expose no
  credential.
- **Prompt injection / agent tool overreach:** N/A in this change (no MCP/agents).
  Forward note for change 12: side-effecting tools (create/patch/delete/activate/
  deactivate/test/bind/rebind) need an explicit confirmation turn + a Verified
  Permissions check for the user.
- **Secrets in durable step results, logs or events:** no durable steps; events/audit
  guarded by `assert_no_secrets` (T-6); the connectivity test is the one value path
  (T-2/R2); `RedactionFilter` on every log record.
- **Mass assignment in TMF PATCH:** covered — T-5 / D8 (name/state/agent immutable,
  closed payload at contract + pydantic + domain level).
- **DLQ replay safety (idempotency):** N/A — no DLQ/durable; idempotency is
  natural-key uniqueness (T-12); outbox publish marking is conditional
  (`WHERE published_at IS NULL`) and consumers dedupe on `eventId`.

## 5. R2 / R3 verdicts (the two flagged risks)

- **R2 — connectivity test fetches the credential value: ACCEPTABLE, build-verified.**
  The design's mitigation is sound and the build holds it: the value is fetched in
  memory only, bounded (one attempt, ≤ 10 s clamped, no customer data), redaction is
  active, the result is a fixed-reason `ModelProfileTestResult`, the value is released
  in a `finally`, and `GetSecretValue` IAM is scoped to the `galaxy-model-*` prefix +
  the m2m path. Sentinel tests assert the value appears in no log record, response or
  rendered result — including when the provider's "error text" carries it. Verified in
  `factory/review-security.md` (T-2 ✓).
- **R3 — any-authenticated read/resolution grant: ACCEPTABLE, build-verified.**
  Resolution returns internal configuration identifiers and the `secretReference` ARN —
  **not** a credential value and not customer PII — and the spec mandates the grant.
  The build holds: read/resolution responses contain no credential value; every
  admin-only mutation/test/audit is Cedar-gated before any side effect and fails closed
  (`403` deny, `503` on policy outage, never allow). The recorded narrowing option
  (resolution → runtime client only) remains a design change, not taken here. Verified
  in `factory/review-security.md` (T-3 ✓).

## 6. Build-verify results

Every build-verify obligation from the lean sketch (T-1…T-12, R2, R3) was verified
against the delivered code in the post-build security review — see
`factory/review-security.md` for the per-threat verification table, the evidence
(tests, audits, `cdk synth` IAM review) and the two **minor** findings (SEC-01 probe
transport does not pin the validated IP; SEC-02 dead `GALAXY_MODEL_SECRET_PREFIX`
config). No blocker or major finding.

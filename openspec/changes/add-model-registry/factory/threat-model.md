# Threat sketch (LEAN, pre-build): add-model-registry

Mode: `threat-model` — **FAST-TRACK lean sketch**, not the full model. Inputs:
`proposal.md`, `design.md` (D1–D12, R1–R5), `specs/model-registry/spec.md`,
`contracts/openapi/model-registry.yaml`, `contracts/asyncapi/model-registry.yaml`,
AGENTS.md §2.5 + §8.6, `galaxy-adk-agents` skill.

> **DEFERRAL NOTE.** The **full STRIDE threat model** and the **security code review**
> are **deferred to post-build (before archive)**. This sketch exists only to give the
> build the key threats + the mitigations it must not miss, and to give a verdict on the
> two risks the design flagged for security (**R2**, **R3**). The post-build review will
> re-derive the full model and verify every "build must verify" item below against code.

Scope is the `model-registry` component only: an internal (no TMF number) admin API +
name-keyed resolution + bindings + connectivity test + hub events + audit. No inbound
callbacks, no durable executions, no MCP tools/agents/UI in this change (seams noted).

---

## 1. Assets & data classification (what must never leak)

| Asset | Class | Where | Rule |
|---|---|---|---|
| **Credential value** (model API key) | **Top secret** | Secrets Manager ONLY (`galaxy-model-*`) | Registry stores/echoes/logs **never**; fetched only by the runtime (change 8) and, bounded, by the connectivity test (R2). |
| Secret **reference** (ARN/name) | Internal identifier | `model_registry_profile.secret_reference` | Safe to return/audit; a pointer, not a value. |
| Profile config (provider, baseUrl, modelId, authType, timeouts, maxTokens, fallback) | Internal config | DSQL + resolution response | Not PII, not a credential; exposed to any authenticated caller (R3). |
| Binding (agent → profile name) | Internal config | DSQL | No secret exposure on rebind. |
| Audit trail (actor, action, changed fields) | Integrity record | `model_registry_audit` | Records reference **identifiers**, never values; admin-readable only. |
| M2M publisher client secret | Secret | `galaxy/dev/model-registry/m2m-client-secret` | Used for hub publish only. |
| Provider `baseUrl` | Admin-supplied URL | profile record | **SSRF target** for the connectivity test (D12). |

No customer PII and no order data in this component. No durable step results exist
(no durable executions), so "secrets in step results" is N/A here — but the connectivity
test is the one value-touching path and is treated as if it were (R2).

## 2. Trust boundaries / entry points

| Boundary | Exposure | Controls |
|---|---|---|
| Admin (Studio user JWT) → mutations, test, audit read | Public HTTP API | Cognito JWT + fail-closed Cedar (`manageModelProfile`, `manageAgentModelBinding`, `testModelProfile`, `readModelRegistryAudit`); `Idempotency-Key` on commands. |
| Agent runtime (client/M2M JWT) → reads + **resolution** | Public HTTP API | Cognito JWT + Cedar `readModelRegistry` (any authenticated `User`/`Client`) — **R3**. |
| Registry → Secrets Manager | AWS-internal | `DescribeSecret` at resolution (existence only); `GetSecretValue` **only** for the connectivity test (R2), IAM scoped to `galaxy-model-*` + the m2m path. |
| Registry → provider `baseUrl` | Outbound HTTPS | Connectivity test only; **SSRF-guarded** (D12), bounded (≤~10 s, one attempt, no customer data). |
| Registry → hub publish | Outbound HTTPS | M2M bearer token bound to `sourceComponent == "model-registry"`; no `events:PutEvents` IAM grant. |

Not applicable: inbound callbacks/webhooks (none); TMF PATCH mass-assignment surface is
present but constrained (D8, see T-5); agents/MCP (seams for changes 8/12).

## 3. Key threats the build must not miss

| # | Threat | Required mitigation (design ref) | Build must verify |
|---|---|---|---|
| **T-1** | **Credential value leaks** via record, response, log, error, audit or event | Secret-reference-only (D3); closed payloads `additionalProperties:false`; a submitted raw value is `400` and never stored/echoed; `galaxy_common.secrets` `RedactionFilter` + `assert_no_secrets` on every log line and outbox envelope (fail-closed). | No code path writes a value to DSQL, a response, a log, an error `message`, or an audit/event field. |
| **T-2 (R2)** | **Connectivity test touches the value** — the one path that fetches it | In-memory only, bounded, never logged/persisted/returned; redaction active; `GetSecretValue` IAM scoped to `galaxy-model-*`; one attempt, no customer data; result is `healthy`/`unhealthy` + a **fixed reason** (`timeout`/`authenticationFailed`/`unreachable`). | The fetched value never enters a log, error, response, trace or step result; the `reason` and any provider error text are **not** echoed with the credential; the value is released after the probe. |
| **T-3 (R3)** | **Any-authenticated read/resolution** exposes internal config | Resolution returns config identifiers + `secretReference` **ARN only, never a value**; admin-only mutations/test/audit stay Cedar-gated; decisions fail closed (`503`). Narrowing option (resolution → runtime client only) is recorded, not taken. | Resolution/read responses contain **no** credential value; a non-admin gets `403` on every mutation/test/audit with **no side effect** (no provider call); policy outage is `503`, never allow. |
| **T-4** | **SSRF via provider `baseUrl`** in the test | D12: resolve host, reject private / link-local / loopback / metadata (`169.254.x`) / reserved ranges **before** connecting (integration-hub pinned-client pattern). | Guard runs **before** any socket connect; tests point `baseUrl` at `169.254.169.254`/RFC1918 and assert rejection pre-connect. |
| **T-5** | **Mass assignment / immutable-field drift** in TMF PATCH | D8: `name` and `state` immutable through PATCH; state changes only via `activate`/`deactivate`; closed payload rejects unknown fields. | PATCH cannot set `name`/`state`; unknown fields → `400`; `agent` immutable on binding PATCH. |
| **T-6** | **Secret in event/audit payload** | `assert_no_secrets` guards the full outbox envelope before the row is written; a `secretReference` change records old/new **reference identifiers** only; events carry identity/state/actor, never a value. | No event or audit row can carry a credential-shaped value; envelope rejected fail-closed if one does. |
| **T-7** | **Authz bypass / fail-open** | Cedar fail-closed; non-admin mutation/test → `403` with no provider call; audit admin-only (`403`, no records). | Every admin action denied for non-admin/Client before any side effect; policy-service down → `503 PolicyServiceUnavailable`, never allow. |
| **T-8** | **Fallback cycle / non-terminating walk** | D6: create/patch walks the `fallbackProfileName` chain with a visited set and rejects a cycle (`400` naming it); self-reference rejected; nonexistent fallback `400`. | Cycle declaration is rejected and the walk terminates; resolution carries the fallback name without walking. |
| **T-9** | **IAM over-grant** | `GetSecretValue`/`DescribeSecret` scoped to `galaxy-model-*` + m2m path; **no** `events:PutEvents` (HTTP publish); no S3/SQS/always-on; `cdk-nag` clean; tagged. | `cdk synth` shows only the listed grants; no wildcard secret access; `cdk-nag` clean. |
| **T-10** | **Hard-coded provider/model id in an agent** | Out of scope here (changes 8/12); the registry makes name-only config possible and rebindable. | (Forward note for `ai-agents` review:) no agent config hard-codes provider/baseUrl/modelId. |
| **T-11** | **Correlation lost** | `X-Correlation-Id` request+response on every op; `correlationid` on events + audit. | Correlation id propagates through HTTP, outbox events and audit rows. |
| **T-12** | **Replay / duplicate create** | Natural-key uniqueness (`name`, `agent`) → duplicate is `409` naming the existing record; `Idempotency-Key` on commands; test is side-effect-free (no key). | Duplicate create never stores a second record; aborted transaction never double-publishes (audit+outbox roll back together). |

## 4. Galaxy-specific checks (§8.6)

- **SSRF via registry URLs:** covered — T-4 / D12 (guard before connect).
- **Callback spoofing (HMAC/OAuth, replay):** N/A — no inbound callbacks; publish is M2M-token-bound.
- **IDOR (PM sees only assigned customers):** N/A — internal capability, no customer/PM-scoped data; reads are any-authenticated by design (R3) and expose no credential.
- **Prompt injection / agent tool overreach:** N/A in this change (no MCP/agents). Forward note for change 12: side-effecting tools (create/patch/delete/activate/deactivate/test/bind/rebind) need an explicit confirmation turn + a Verified Permissions check for the user.
- **Secrets in durable step results, logs or events:** no durable steps; events/audit guarded by `assert_no_secrets` (T-6); the connectivity test is the one value path (T-2/R2).
- **Mass assignment in TMF PATCH:** covered — T-5 / D8 (name/state immutable, closed payload).
- **DLQ replay safety (idempotency):** N/A — no DLQ/durable; idempotency is natural-key uniqueness (T-12).

## 5. R2 / R3 verdicts (the two flagged risks)

- **R2 — connectivity test fetches the credential value: ACCEPTABLE, with build-verify.**
  The design's mitigation is sound: the value is fetched in memory only, bounded (one
  attempt, small timeout, no customer data), redaction is active, and `GetSecretValue`
  IAM is scoped to the `galaxy-model-*` prefix. The build **must** ensure the fetched
  value never enters a log, error, response, trace or step result, and that the probe's
  `reason` / any provider error text is never echoed alongside the credential. This is
  the single highest-risk line in the component; the post-build review will assert it
  directly.
- **R3 — any-authenticated read/resolution grant: ACCEPTABLE, with build-verify.**
  Resolution returns internal configuration identifiers and the `secretReference` ARN —
  **not** a credential value and not customer PII — and the spec mandates the grant. The
  build **must** ensure read/resolution never exposes a secret value or raw provider
  credentials beyond what runtime resolution needs, and that admin-only mutations
  (create/update/delete/activate/deactivate/rebind/test/audit) stay Cedar-gated and fail
  closed. The recorded narrowing option (resolution → runtime client only) is a design
  change, not taken here; if the factory prefers it, route through `technical-designer`.

No blocker or major finding against the design: every required mitigation for the
pre-build surfaces is present. The items above are **build-verify** obligations, to be
confirmed in the post-build security review.

## 6. Deferred to post-build (before archive)

- Full STRIDE threat model (all surfaces, likelihood/impact, design-coverage column).
- Security code review (`review-security`): authn/authz on every route, input validation,
  parameterized SQL, no `eval`/`exec`, safe deserialization, secrets hygiene
  (`git grep` for key/secret/password/token), dependency audits (`npm audit`, `pip-audit`),
  `cdk synth` + `cdk-nag`, and direct verification of T-1…T-12 and the R2/R3 items above.

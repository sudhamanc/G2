# Threat model: add-intake-routing-and-agreement (pre-build, STRIDE)

Mode: `threat-model` (after detailed design, before build). Inputs: `design.md`
(HLD Security + `## Detailed design` — Security and IAM, Error model, Handlers,
Integration, Data model), `proposal.md`, `specs/product-ordering/spec.md`,
`specs/integration-hub/spec.md`, `specs/simulators/spec.md`, ADR-0018 (hub invoke
path-parameter substitution), ADR-0019 (routing-rule conditions), contracts
`product-ordering.yaml` 1.1.0, `integration-hub.yaml` 1.1.0, `simulators/cpq.yaml`
1.1.0, AGENTS.md §7/§8.6. Verified against the **delivered** integration-hub
guard (`services/integration-hub/src/integration_hub/ssrf.py`, `invoke.py`,
`transports.py`, `domain.py`) and the delivered idempotency gateway
(`packages/py-common/src/galaxy_common/idempotency.py`).

**Verdict: PASS** (minor-only — see §6). No blocker or major. The flagged LLD
decisions D10/D11/D13/D15 are confirmed acceptable (§5). The security-relevant
surfaces named in the handoff (path-param substitution, routing predicate
library, agreement read, validation results, admin rule APIs) are all covered by
the design; the residual items are build-verification points and accepted
residuals, not design gaps.

Companion artifact (future): `factory/review-security.md` — the security code
review of the delivered build against this model.

---

## 1. Assets and data classification

| Asset | Classification | Where | Notes |
|---|---|---|---|
| ProductOrder (incl. `agreementReference`, `intakePath`, `contractedValueValidation`) | Business-confidential (enterprise customer refs + contracted commercial values; **not** natural-person PII) | DSQL `product_order` (+ new columns), served by the order read API, carried on `ProductOrderCreateEvent`/`ProductOrderStateChangeEvent` | The order read posture is **auth-only** (delivered): any valid token may read any order. Contracted values ride on it — recorded residual (§6.4) |
| Contracted values (agreement quantities, characteristics, pricing, period) | Business-confidential | Agreement system (external; CPQ simulator stands in); mirrored onto the order as `contractedValueValidation` checks | Only `pass` outcomes are recorded (a violation rejects and is never stored) |
| Intake routing rules / contracted-value validation rules | Internal configuration (routing logic, thresholds) | DSQL `intake_routing_rule`, `contracted_value_validation_rule` | Commands gated by `manageIntakeRules` (catalogManager + admin); **reads auth-only** |
| Agreement-system API key (`X-Api-Key`) | Secret — Secrets Manager only | `galaxy/dev/cpq-simulator/api-key` + hub-managed mirror `galaxy/dev/integration-hub/registry/agreement-system/api-key` | ARN references only; the hub reads it to authenticate the agreement read; the simulator reads its own copy; never in code/repo/db/logs/events |
| product-ordering M2M client secret | Secret — Secrets Manager only | ComponentIdentities pattern (`galaxy/dev/product-ordering/m2m-client-secret`) | Used for the hub `/invoke` bearer + catalog reads; never logged/cached/returned |
| Idempotency records (incl. persisted routing rejections) | Ephemeral, principal-scoped | DynamoDB `galaxy-idempotency` (24 h TTL) | Keys are `{handler}#{principal}#{hash(resolved_key)}` — a rejection body is only ever replayed to the **same** principal |
| Agreement payloads (raw TMF651) | Business-confidential | Hub invoke result `data` (in memory only) | Never logged in full (redacted summaries + hashes, the hub's pattern); no durable step results (synchronous read) |

No model API keys are touched by this change (no new agents, no model-profile
changes). No new PII class is introduced.

## 2. Trust boundaries and entry points

| Boundary / entry point | AuthN | AuthZ | Notes |
|---|---|---|---|
| `POST /tmf-api/productOrderingManagement/v5/productOrder` (sync create, incl. `agreementReference`) | Cognito JWT (handler-side; audience = PKCE web client + CPQ M2M client id) | Cedar `manageProductOrder` (fail-closed) + `Idempotency-Key`/`externalId` | Routing → catalog → agreement precedence; mis-routed → 400 |
| `PATCH …/productOrder/{id}` | JWT | Cedar `manageProductOrder` | Closed allowlist; `agreementReference`/`intakePath`/`contractedValueValidation` **not** patchable |
| `GET …/productOrder[/{id}]` | JWT | auth-only (delivered read posture) | Carries the new extension fields |
| `GET\|POST …/intakeRoutingRule`, `GET\|PATCH …/intakeRoutingRule/{id}` (and `contractedValueValidationRule`) | JWT | **commands:** Cedar `manageIntakeRules` (fail-closed; catalogManager + admin). **reads:** auth-only | New action; deny → 403 + audit, VP error → 503 + audit |
| SQS order-intake queue (async entry) | **IAM-only** (queue policy is the authorization boundary — delivered AR-1) | none on the message | Same idempotent accept module; routing rejection logged+acked, 503 raised → DLQ after 5 |
| Hub seam `POST {GALAXY_HUB_URL}/invoke` | M2M bearer (product-ordering client) | `hub_caller` gate (registered + enabled row) | Fixed stack-config URL — no caller-supplied URL; `mode: http`, no callback |
| Hub → agreement system (`GET /tmf-api/agreementManagement/v5/agreement/{id}`) | Registry entry `X-Api-Key` (secret in hub-managed namespace) | SSRF guard (registered-host pinning) + rate limit | The one outbound call this change adds; synchronous |
| CPQ simulator agreement surface `/tmf-api/agreementManagement/v5/agreement[/{id}]` | `X-Api-Key` (`agreementApiKey` scheme) | — | Read-only (GET); stands in for the agreement system; repointable to live |
| CPQ simulator control surface `/_sim/cpq/agreements*` (seed/state) | Cognito JWT (PKCE audience) | delivered `admin` role (handler-side, fail-closed) | Demo-only; distinct auth from the agreement surface |
| product-catalog read | product-ordering M2M token | auth-only read | Delivered (ADR-0009); unchanged |
| Event publish (hub boundary) | M2M bearer | publish binding | Delivered; unchanged event types |

**Out of scope for this change (seams noted):** no callbacks (the agreement read
is synchronous — no `callback_correlation` row), no durable executions, no new
agents/MCP tools, no new UI screens, no new event types, no new connector
transport. The order-intake agent's existing tools surface the new rejection
reasons through the same TMF-shaped `Error` (no new untrusted-input path).

## 3. STRIDE table

L/I: L = low, M = medium, H = high (showcase, dev, no real customer data yet).
"Design covers" = the design already specifies the mitigation (with the design.md
ref); verified-in-build is recorded later in `review-security.md`.

| # | Threat (STRIDE) | Affected element | L/I | Required mitigation | Design covers |
|---|---|---|---|---|---|
| T-1 | **S** — Unauthorized intake-rule configuration: a non-catalogManager (incl. a customer PM or the CPQ M2M client) creating/updating/disabling/reordering routing or validation rules | rule create/PATCH routes | M/M | Cedar `manageIntakeRules` (fail-closed), granted to `catalogManager` + admin only; `principal is User` — a machine client is never admitted; deny → 403 + audit, VP down → 503 (never allow); reads auth-only | Yes — D7, Security and IAM |
| T-2 | **S** — Agreement-path bypass: a complex order submitted as transactional to skip the agreement read + contracted-value validation | routing evaluation, intake | M/M | First-match-wins routing over the stored rule order; the shipped default all-agreement rule set routes any complexity signal to the agreement path; an agreement-path order **must** carry an `agreementReference` and pass verification + contracted-value validation; a violation rejects (nothing stored) | Yes — D4, D9, D14, ADR-0019 |
| T-3 | **I/E** — SSRF via path-parameter substitution: a payload value redirecting the agreement read to another host or an internal/metadata address | hub invoke, ADR-0018 | M/**H** | Substitution resolves `{name}` ← `payload[pathParams[name]]`, stringifies and `quote(value, safe="")` (encodes `/ ? # : @ [ ] %` … so the value can never break out of its path segment), substitutes **before** the SSRF guard; the guard validates the fully-substituted URL with **registered-host pinning** (`registered_host = parse_url(base_url).host`), https-only, port 443, no userinfo, resolve-validate-pin, redirects never followed. The target host is always the registry entry's base endpoint | Yes — ADR-0018, D5, hub contract `pathParams` (verified sound — §4) |
| T-4 | **I/E** — SSRF via `agreementReference.href`: the platform fetching a caller-supplied URL | agreement client | M/H | The agreement read resolves by **id** only (`payload {agreementId}` → path-param substitution); the `href` is stored for retrieval/reference but **never fetched**. No caller-supplied URL is ever fetched by product-ordering | Yes — D5, agreement client call shape (build-verify: §6.2) |
| T-5 | **I** — Routing-rule predicate injection: code execution via a rule condition (eval/JSONata/expression) | routing evaluation, rule save | M/H | Conditions are **data, not code**: restricted typed predicates `{field, op, value}` over a fixed vocabulary, implicit AND, evaluated by one shared pure dependency-free module (no `eval`/`exec`, no expression engine, no I/O, no clock/randomness); save-time vocabulary check (unknown field / invalid op / type mismatch / invalid targetPath → 400) | Yes — D4, ADR-0019 (verified sound — §4) |
| T-6 | **T** — Mass assignment on rule create/PATCH: setting `seeded`, `conditionVersion`, `id`, `href`, `createdAt/By`, `updatedAt/By` | rule create/PATCH | M/M | Closed payloads (`additionalProperties: false`): create allowlist `{name, description, condition, targetPath, enabled, priority}`; patch allowlist the same; `conditionVersion` server-stamped (enum `1.0`), `seeded` read-only, identity/timestamps server-assigned; unknown key → 400 naming the key | Yes — contracts, D7 (verified — §4) |
| T-7 | **T** — Mass assignment on TMF622 PATCH: patching `intakePath`/`agreementReference`/`contractedValueValidation` to forge the intake path or validation results | ProductOrder PATCH | M/M | `ProductOrderUpdate` allowlist unchanged (`{description, category, priority, requestedStartDate, requestedCompletionDate, place, relatedParty, billingAccount}`); the three new fields are **not** patchable; `intakePath`/`contractedValueValidation` are server-assigned at acceptance and rejected on create | Yes — contracts, D12 (verified — §4) |
| T-8 | **I** — Credential/secret leakage: the agreement API key or M2M secret in code, env files, logs, events, error bodies, step results, the repo | all functions | M/**H** | Secrets Manager ARNs only; the agreement key lives only in the two secret paths; agreement payloads never logged in full (redacted summaries + hashes); no durable step results (synchronous read); M2M token/secret never logged/cached/returned; secrets grep clean at review | Yes — Security and IAM, D15 (build-verify: §6.5) |
| T-9 | **I** — Error leakage on the agreement read: a target 401/403 (credential misconfiguration) echoing the target's response body or internal detail to the caller | agreement client, D13 | L/M | The hub classifies a non-2xx by status only (`classify_http_status` → generic `"target responded <status>"`; the target body is **never** echoed — verified in `domain.py`/`transports.py`); the platform maps by error **code**, not by parsing the message; the 400 names the agreement + the fact of rejection, the operator resolves the credential via the registry/hub logs | Yes — D13 (confirmed — §5) |
| T-10 | **T** — Idempotency replay cross-principal leakage: a persisted routing rejection replayed to a different caller | idempotency gateway, D11 | L/M | Idempotency keys are principal-scoped (`{handler}#{principal}#{hash(resolved_key)}`); a persisted rejection body is only ever replayed to the **same** authenticated principal; the rejection names the fired rule (low sensitivity; the caller submitted the order) | Yes — D11, delivered gateway (verified — §4) |
| T-11 | **D** — Agreement-system outage / slow read DoS on intake | agreement path | M/M | Clean 503 `AgreementSystemUnavailable` (nothing stored, key not consumed); bounded by the registry timeout policy (`connectMs 3000`, `readMs 15000`) + the hub rate limit; transactional intake, reads and rule management keep working; retry with the same key creates exactly one order | Yes — D13, Risks, NFRs |
| T-12 | **S** — Agreement read as an oracle: probing agreement existence/state via rejection reasons | agreement verification | L/L | The caller is a trusted M2M (CPQ); rejection reasons disclose the agreement id + state (e.g. "suspended") and the party-mismatch reason — low sensitivity, no secrets; the read only happens for agreement-path orders | Yes (accepted residual — §6.5) |
| T-13 | **E** — hub_caller over-broad target scope: product-ordering's caller row permitting invocation of systems other than the agreement system | hub seam | L/M | The `hub_caller` row is a **caller gate** (registered + enabled), not a target-system allowlist — a **delivered** hub posture (billing-bridge/inventory-sync already consume the seam); product-ordering's code invokes only the configured agreement system (`GALAXY_AGREEMENT_SYSTEM_ID`); the actual usage is scoped even though the capability is general | Yes (delivered residual — §6.6, out of scope) |
| T-14 | **I** — Contracted-value exposure: business-confidential contracted values on an auth-only-readable order | order read, events | L/M | Data classified business-confidential (not PII); the auth-only read posture is **delivered** (orders were already auth-only-readable); agreement reference + validation results ride the order and the existing events; customer scoping arrives with changes 19–23 | Yes (accepted residual — §6.4) |
| T-15 | **T** — Malformed/hostile agreement response: a crash or a silent pass on a bad payload | agreement client, validation | L/M | Malformed payload (missing `id`/`status`/`engagedParty`/`agreementPeriod`/`agreementItem`) → 503 (defensive, nothing stored); incomparable values (type mismatch) → a **violation** (conservative: reject, never silently pass); validation is deterministic comparison code (no eval) — no injection; Pydantic validation at the boundary | Yes — D13, validation (build-verify: §6.7) |
| T-16 | **S** — Simulator agreement surface exposed beyond dev / api-key leak | CPQ simulator | L/M | The surface is the **simulator** (dev, seeded demo data — not real pricing); read-only (GET); `X-Api-Key` in Secrets Manager; follows the NRM/inventory precedent; repoint-to-live is configuration-only and the live system carries its own auth; deployed only to dev | Yes — D15 (accepted residual — §6.3) |
| T-17 | **R** — Repudiation: who created/changed a rule | rule rows | L/L | `createdBy`/`updatedBy` stamped (acting identity: user sub or client id); `createdAt`/`updatedAt`; the registry + rule changes carry the delivered audit trail | Yes — data model |
| T-18 | **S** — Callback spoofing | — | — | **N/A** — this change adds **no callback** (the agreement read is synchronous; no `callback_correlation` row). The registry entry's `callback` config is the precedent's shape, unused for a sync read. The delivered hub callback receiver is out of scope (covered by the integration-hub change's model) | N/A — recorded |
| T-19 | **I** — Prompt injection / agent tool overreach | — | — | **N/A** — no new agents, no new MCP tools, no UI in this change. The agreement data is processed by deterministic validation code, not an LLM; the order-intake agent consumes the API (rejection reasons), not raw agreement data. Seam recorded: a future agent reading agreement data must treat it as untrusted | N/A — recorded seam |

## 4. Galaxy-specific checks

| Check | Result |
|---|---|
| **SSRF via registry URLs** (allowlist; block private, link-local, metadata ranges) | **Covered.** The agreement read goes through the hub's delivered SSRF guard. The path-param substitution is **verified sound**: `quote(value, safe="")` leaves only unreserved chars (`A-Za-z0-9_.-~`) unencoded, so `/ ? # : @ [ ] %` and control chars are all percent-encoded — a value can never introduce a new path segment, query, fragment or userinfo, and `//evil.example.com/x` becomes a single encoded segment. The guard then validates the **fully-substituted** URL with registered-host pinning (`registered_host = parse_url(base_url).host`), https-only, port 443, no userinfo, resolve-validate-pin (no DNS TOCTOU), redirects never followed. The host is always the registry entry's base endpoint; the `baseUrl` itself is SSRF-validated at save time. **Path traversal** (`../../admin`) encodes to `..%2F..%2Fadmin` — one segment; any traversal handling is the target's concern, and the target is a registered, validated system (not an SSRF vector for Galaxy). Missing/empty payload value → non-retryable `missing-path-param`, no request sent |
| **Callback spoofing** (HMAC or OAuth, replay protection) | **N/A** — no callback in this change (synchronous agreement read; no `callback_correlation` row). The registry entry's `callback` config is unused for a sync read |
| **IDOR** (a PM sees only assigned customers, enforced by Verified Permissions) | **Partial / recorded residual.** Rule **commands** are gated by `manageIntakeRules` (catalogManager + admin, fail-closed) — a customer PM cannot configure rules (403). Rule/order **reads** are auth-only (the delivered read posture — no customer scoping yet), so contracted values on an order are visible to any authenticated caller. Consistent with the delivered posture; customer scoping arrives with changes 19–23. Revisit point, not a defect |
| **Prompt injection through tool outputs/documents; agent tool overreach** | **N/A** — no new agents/MCP tools/UI in this change. The agreement data is processed by deterministic validation code, not an LLM. Seam recorded (T-19): a future agent reading agreement data must treat it as untrusted and permission-gate side-effecting tools through identity-access |
| **Secrets in durable step results, logs or events** | **Covered (build-verify).** No durable executions in this change (synchronous read), so no durable step results. The agreement API key + M2M secret live only in Secrets Manager; agreement payloads are never logged in full (redacted summaries + hashes); the hub's `target-4xx` message is generic (no target body echoed). Review must grep `services/product-ordering`, `services/integration-hub`, `simulators/cpq` for hardcoded secrets and confirm the key never reaches a log/event/error body |
| **Mass assignment in TMF PATCH** | **Covered.** Rule create/patch payloads are closed (`additionalProperties: false`) against `{name, description, condition, targetPath, enabled, priority}`; `seeded`/`conditionVersion`/identity/timestamps are server-assigned and rejected on patch. `ProductOrderUpdate` allowlist unchanged — `agreementReference`/`intakePath`/`contractedValueValidation` are not patchable and the latter two are rejected on create. Closed Pydantic models (`extra=forbid`) + contract `additionalProperties: false` (Schemathesis exercises it); parameterized SQL only; no `eval`/`exec` |
| **DLQ replay safety (idempotency)** | **Covered.** Sync: routing rejections are persisted and replayed to the **same** principal (principal-scoped keys); agreement 503s and all 5xx propagate (key not consumed → retry re-evaluates → exactly one order). Async: no idempotency gateway — the delivered `UNIQUE(external_id)` guard is the dedupe; a routing rejection is logged+acked (permanent), a 503 raises → redelivery → DLQ after 5; DLQ redrive re-runs the same accept handler under the UNIQUE guard (a replay is a duplicate-key no-op). The hub invoke is idempotency-wrapped (a `failed` result does not consume the key) |

## 5. Flagged LLD decisions — confirmations

- **D10 (TMF651 contract derived from published v4.0.0 + declared extensions;
  v5 OAS portal-only).** Not a security concern. The risk is field-name drift
  against a live system; the design pins the agreement client's field names in one
  place (`agreement.py`), so a drift is a one-line change. **Accepted.**
- **D11 (routing rejections persisted in the idempotency layer — a scoped ICA-03
  exception; agreement-validation 400s and all 5xx propagate).** **Accepted.**
  The persisted rejection is principal-scoped (no cross-principal replay, T-10);
  replaying the original rejection is the spec's explicit intent ("return the
  original result, including the rejection"). Correctness note (not a defect): a
  routing rejection is replayed even if the rule set has since changed — the
  caller must use a **new** idempotency key to force re-evaluation. The async
  entry has no gateway and re-evaluates deterministically under the UNIQUE guard.
- **D13 (agreement-read failure mapping; the 401/403 edge).** **Confirmed
  acceptable — no seam-extension spec delta needed.** A target 401/403
  (credential misconfiguration) surfacing as the `target-4xx` 400 is semantically
  a platform fault reported as a client error, but there is **no security impact**:
  the hub's classifier emits a generic message (`"target responded <status>"`) and
  never echoes the target's response body (verified in `domain.py`
  `classify_http_status` / `transports.py`), so nothing leaks to the caller; the
  platform maps by error code, not by parsing the message. **Two build conditions
  (minor):** (a) the 400 message must name only the agreement + the fact of
  rejection — never the target's response body or internal detail; (b) the hub
  should log the target status distinctly so a credential failure is alertable to
  an operator (it currently looks like client-error traffic). A structured target
  status on `ConnectorError` is a reasonable future seam change but is correctly
  out of scope here (it would alter the ADR-0016 wire shape).
- **D15 (agreement surface api-key auth, `X-Api-Key`, not the control API's admin
  JWT).** **Accepted.** The surface is the simulator (dev, seeded demo data),
  read-only (GET), the key is in Secrets Manager, and it follows the NRM/inventory
  precedent; repoint-to-live is configuration-only and the live system carries its
  own auth. **Build-verify:** the agreement surface (`agreementApiKey`) and the
  control surface (admin JWT) are distinct auth schemes on the same deployed API —
  the build must keep them independently enforced (a request to the agreement
  surface must not fall through to the admin-JWT path or vice versa).

## 6. Accepted residuals and build-verification points

**Accepted residuals (recorded, not build defects):**

1. **T-13 — hub_caller is a caller gate, not a target-system allowlist** (delivered
   hub posture). Product-ordering invokes only the configured agreement system, but
   the capability is general. Out of scope for this change.
2. **T-12 — agreement read as an oracle.** The trusted M2M caller can learn an
   agreement's existence/state via rejection reasons. Low sensitivity.
3. **T-16 — simulator agreement surface behind a static api-key.** Dev-only,
   read-only, demo data; NRM/inventory precedent.
4. **T-14 — contracted values on an auth-only-readable order.** Consistent with the
   delivered read posture; customer scoping arrives with changes 19–23.
5. **T-2 — the routing rule set is the security control for the agreement path.** A
   gap in the rule set (or CPQ not submitting the declared complexity-signal
   characteristics) lets a complex order through as transactional. This is a
   data-quality/product-ops coupling recorded in ADR-0019's consequences; the
   shipped default rule set covers the baseline's complexity signals.

**Build-verification points (for `review-security.md` — the code review must
confirm each):**

1. **T-3/T-4 — substitution + id-only read.** The agreement read resolves by
   `agreementReference.id` only; the `href` is never fetched; substitution uses
   `quote(value, safe="")` before the SSRF guard; the guard runs on the
   fully-substituted URL with registered-host pinning.
2. **T-5 — predicate library is pure.** No `eval`/`exec`/expression engine in
   `routing.py`; save-time vocabulary validation rejects unknown field/op/type.
3. **T-6/T-7 — closed payloads.** Rule create/patch and ProductOrder PATCH reject
   server-assigned keys (400 naming the key); `intakePath`/`contractedValueValidation`
   are never accepted from a client.
4. **T-8 — secrets grep clean.** No hardcoded key/secret in
   `services/product-ordering`, `services/integration-hub`, `simulators/cpq`; the
   agreement key never reaches a log, event, error body or step result.
5. **D15 — independent auth routing.** The agreement surface (`X-Api-Key`) and the
   control surface (admin JWT) are enforced independently on the shared API.
6. **T-15 — agreement response validated.** Pydantic validation at the boundary;
   malformed → 503; type mismatch → violation (fail closed, never a silent pass).
7. **IAM least privilege.** The CPQ simulator function role's new `GetSecretValue`
   is scoped to `galaxy/dev/cpq-simulator/api-key` (no wildcard); no new execution
   roles; `cdk-nag` clean.

## 7. Verdict

**PASS.** The design covers every security-relevant surface named in the handoff
and the flagged decisions D10/D11/D13/D15 are confirmed acceptable. The items in
§6 are build-verification points and accepted residuals — none is a blocker or a
major, so no issue is routed to `technical-designer` or `solution-architect`. The
build-verification points are carried into the security code review
(`factory/review-security.md`) against the delivered code.
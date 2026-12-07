# Threat model — add-integration-hub (integration-hub)

- **Stage:** threat-model (after LLD) · **Author:** security-reviewer · **Date:** 2026-12-07
- **Inputs:** `proposal.md`, `design.md` (HLD + LLD), `specs/integration-hub/spec.md`,
  `contracts/openapi/integration-hub.yaml`, ADR-0011/0012, AGENTS.md §2.3/§8.6,
  `galaxy-integration-hub` skill.
- **Verdict:** **PASS** (cycle-1 re-run, 2026-12-07). Original verdict:
  CHANGES_REQUESTED — 2 major design gaps (TM-IH-04, TM-IH-06), 6 minor.
  All eight findings F-01…F-08 are verified fixed in `design.md` +
  `contracts/openapi/integration-hub.yaml` at commit `e3cd85d` — see §7.
  Board threads m-0307…m-0314 answered in-thread (m-0315…m-0322) and resolved.

---

## 1. Assets and data classification

| Asset | Classification | Where it lives | Notes |
|---|---|---|---|
| Registry auth secrets (API key, basic password, OAuth2 client secret) | **Secret** | Secrets Manager only (`galaxy/dev/integration-hub/registry/<systemId>/*`); registry stores ARNs only | Never displayed, logged, stored in snapshots or step results (D12) |
| Inbound callback HMAC secrets (per system) | **Secret** | Same namespace | Sender-side leg of callback auth |
| Receiver callback HMAC secrets (per caller) | **Secret** | `galaxy/dev/<caller>/callback-hmac`, owned by caller stacks | Hub signs completions with these; distinct from registry secrets (§8.3) |
| Registry entries (base URLs, auth config, operation paths, mappings) | **Internal / business-confidential** | DSQL `hub_system`, `hub_mapping` | Reveals internal system topology and payload shapes — see TM-IH-04 |
| Mapped completion results | **Business-confidential** (enterprise customer references) | `galaxy-hub-callback-correlation` (TTL 7 d), caller stores | Never logged in full; redacted summaries + hashes only |
| Uploaded OpenAPI descriptions | **Untrusted third-party content** | S3 `galaxy-dev-integration-hub-openapi` | Parsed server-side; later read by the future onboarding agent — prompt-injection surface (future change) |
| Audit trail (`hub_system_version`) | **Integrity-critical** | DSQL, append-only | Actor + changed fields; the accountability record for registry changes |
| Correlation ids / idempotency keys | Low sensitivity | Logs, DynamoDB | Must not carry secrets; log-injection vector if unsanitized |
| Caller M2M client ids, `hub_caller` registry | **Configuration integrity-critical** | DSQL `hub_caller`, CDK-seeded | Deploy-time only — no runtime write path (explicit, §2.1 note) |

No PII in this change's data paths (walking skeleton); no customer-scoped data
in the hub (platform configuration), so classic IDOR does not apply — but the
read-authz gap TM-IH-04 is the hub's version of that problem.

## 2. Trust boundaries and entry points

| # | Boundary | Entry points | Authentication |
|---|---|---|---|
| B1 | Internet → hub API | Management API `/tmf-api/integrationHubManagement/v5/*` | Cognito JWT (RS256, JWKS) + fail-closed Cedar on commands |
| B2 | Caller components → hub | `POST /invoke`, `POST /poll` | M2M bearer (audience = hub + caller client ids) + `hub_caller` gate (`enabled=true`) |
| B3 | External systems → hub | `POST /callbacks/{systemId}` | Per-entry HMAC (`X-Galaxy-Signature` over `<timestamp>.<raw body>`, 5-min window, constant-time) **or** OAuth bearer; never user tokens |
| B4 | Hub → registered systems | SSRF-guarded pinning HTTPS transport (D8/§5); queue transport (AWS SDK) | Per-entry registry credentials (Secrets Manager at call time) |
| B5 | Hub → caller components | Signed `POST {hub_caller.callback_url}` (fast path + delivery sweeper) | Receiver-secret HMAC — URL is deploy-time data, not runtime data |
| B6 | Hub → AWS data planes | DSQL (IAM auth token), DynamoDB, S3, Secrets Manager, Verified Permissions, Cognito JWKS | Least-privilege IAM per function (§8.2) |
| B7 | Scheduler → hub | Health sweeper (1-min), delivery sweeper (1-min) | EventBridge Scheduler invoke, scoped to the hub's own functions |

The hub emits and consumes **no bus events** (D13), so there is no event
boundary; there are **no durable executions inside the hub** and no step
results; there are **no agents/MCP tools** in this change (future agent writes
mapping proposals through the `proposed` status, human-activated — D7).

## 3. STRIDE analysis

Threat ids `TM-IH-nn`. "Covered" cites the design element; **gaps** are
(original cycle-1 analysis — every gap marked below is resolved in §7):
carried into §5 as findings.

### Spoofing

| ID | Threat | Element | L/I | Mitigation | Covered? |
|---|---|---|---|---|---|
| TM-IH-01 | Forged or replayed inbound callback resolves a wait | B3 receiver | M/H | HMAC over `<timestamp>.<raw body>` (raw bytes — no re-serialization ambiguity), constant-time compare, 5-min window; exactly-once conditional write `state='pending'` (§4.1/§4.3) makes any replay within or after the window a no-op (`duplicate`) | **Yes** (D3, §4.2, §4.3) |
| TM-IH-02 | Unregistered/disabled component invokes the seam | B2 | M/M | M2M audience gate + `hub_caller` lookup by verified `client_id` → `403 CallerNotRegistered` (§3.1/§3.2) | **Yes** (D11) |
| TM-IH-03 | User (Cognito) token presented to the callback receiver | B3 | L/M | Receiver authenticates by signature/OAuth only, "never user tokens" (§3.1); a user JWT fails HMAC verification | **Yes** — verify in code review that the receiver has no JWT fallback path |
| TM-IH-04 | **Customer PM persona reads the integration registry** (endpoints, secret ARNs, operation paths, mappings = internal topology recon) | B1 reads | M/M | Design: "reads are auth-only" (D11); the hub API audience includes the PKCE client, and customer PMs are users of the same pool | **No — gap** → finding F-01 |

### Tampering

| ID | Threat | Element | L/I | Mitigation | Covered? |
|---|---|---|---|---|---|
| TM-IH-05 | Callback payload tampering in transit | B3 | L/M | HMAC covers the raw body; payload additionally validated against the active response mapping before any state change (§4.2 step 4) | **Yes** |
| TM-IH-06 | Malicious registry write redirects outbound calls or exfiltrates payloads via the queue transport | B1/B4 | L/H | Registry writes: Cedar `manageIntegrationSystem` + immutable audit version + SSRF re-validation on save; host pinned to registered `baseUrl` in both modes (§5 step 2). **But** the `queue` destination is free-form registry data ("SQS queue URL or EventBridge event bus name", contract line ~2259) with **no validation rule and no IAM grant specified** for the router (§8.2 lists no SQS/EventBridge permissions) | **Partial — gap** → finding F-02 |
| TM-IH-07 | Audit-trail tampering (erase/rewrite a registry version) | DSQL `hub_system_version` | L/M | Append-only at the application level (no update/delete path, §2.1); DSQL IAM is cluster-wide, so a compromised role could bypass — accepted at showcase scale | **Yes (accepted)** |
| TM-IH-08 | Mapping injection — a crafted JSONata expression escapes its sandbox, reads secrets, or DoSes evaluation | `hub_mapping` → invoke pipeline | M/H | jsonata-python: pure evaluation, no network/file functions by construction; guardrails `timeout`/`stack`/`sequence` (§3.6); compile-validated at save; `proposed → active` requires a human; mappings evaluate **data only** — secrets are injected at the transport layer, never in the mapping input | **Yes** — build-time verification of the package's timeout-enforcement mechanism remains an LLD open item (acceptable) |
| TM-IH-09 | Idempotency-key replay across principals / cross-caller result theft | `galaxy-idempotency` | L/M | Principal-scoped effective keys `{handler}#{principal}#{hash(key)}` (§3.3); failed results don't consume the key | **Yes** (D5) |

### Repudiation

| ID | Threat | Element | L/I | Mitigation | Covered? |
|---|---|---|---|---|---|
| TM-IH-10 | Unattributed registry/mapping changes | Audit | M/M | `hub_system_version`: actor + timestamp + changed fields, immutable (§2.1); Cedar denies and VP errors audited (§Security) | **Yes** for registry; **test calls are not audited** → finding F-08 (minor) |

### Information disclosure

| ID | Threat | Element | L/I | Mitigation | Covered? |
|---|---|---|---|---|---|
| TM-IH-11 | Secret leakage (registry, callback, receiver secrets) | All | M/Critical | ARN references only; inline secret value → `400 InlineSecretValue`; `GetSecretValue` scoped to the two namespaces (D12); `assert_no_secrets` on every log line and idempotency-stored response; full payloads never logged (redacted summaries + hashes); hub emits no events and has no step results, so no event/step-result leak path exists | **Yes** |
| TM-IH-12 | Registry reconnaissance by an authenticated non-engineer | B1 reads | M/M | — | **No — same gap as TM-IH-04** → F-01 |
| TM-IH-13 | Business data at rest in the correlation store | DynamoDB | L/M | TTL-bounded (7 d), never logged in full, access only via the hub's IAM-scoped role; durable callers never touch the table directly | **Yes (accepted)** |
| TM-IH-14 | `systemId` enumeration via callback receiver (`404` vs `401` oracle) | B3 | L/L | The `404` for unregistered systems is **spec-mandated** (scenario "Callback for an unregistered system is rejected"); registry ids are kebab-case config, not credentials | **Accepted (spec)** — no action |

### Denial of service

| ID | Threat | Element | L/I | Mitigation | Covered? |
|---|---|---|---|---|---|
| TM-IH-15 | Unauthenticated flood of `/callbacks/{systemId}` — the receiver does a DSQL system lookup **before** auth (§4.2 step 1), so every garbage request costs a DSQL read | B3 | M/M | No API Gateway stage/route throttling is specified anywhere in the design | **No — gap** → finding F-07 (minor) |
| TM-IH-16 | OpenAPI upload abuse: oversized document or YAML alias-expansion bomb (`yaml.safe_load` is bomb-vulnerable); stored doc later served back | B1 upload | M/M | Parse check only ("parsable OpenAPI 3.x"); no size cap, no alias/depth guard, no content-type/nosniff pin on `GET …/content` | **No — gap** → finding F-05 (minor) |
| TM-IH-17 | JSONata resource exhaustion (runaway expression) | Invoke pipeline | M/M | `timeout`/`stack`/`sequence` guardrails; timeout → `mapping-timeout` (retryable), no partial payload sent (§3.6) | **Yes** — verify the timeout mechanism actually preempts a single long-running operation at build time (LLD open item) |
| TM-IH-18 | Target-system overload / hub abuse via invoke | B2/B4 | M/M | Per-system token bucket (D9); throttled → retryable `rate-limited`; endpoint never called beyond the limit | **Yes** (inbound per-caller throttling is covered by F-07's API Gateway throttling) |
| TM-IH-19 | Delivery-sweeper retry storm against a dead caller | B5 | L/L | Bounded backoff (60 s → 30 min cap, max 10 attempts), then metric + audit, TTL bounds the row (§4.4) | **Yes** |

### Elevation of privilege

| ID | Threat | Element | L/I | Mitigation | Covered? |
|---|---|---|---|---|---|
| TM-IH-20 | SSRF: reach cloud metadata / private ranges via the outbound transport | B4 | M/Critical | Resolve-validate-pin transport (D8/§5): https only; host must equal the registered `baseUrl` host in **both** modes; **all** resolved IPs validated (`ipaddress`: private/loopback/link-local incl. `169.254.169.254`/reserved/multicast/unspecified); socket connects to the validated IP with SNI/Host preserved (closes the rebinding TOCTOU); per-call re-resolution; **redirects never followed** (`3xx → target-redirect`, non-retryable); save-time validation runs the same checks. Verified on this machine: IPv4-mapped `::ffff:169.254.169.254` → `is_private=True` (caught); NAT64 `64:ff9b::` → `is_reserved=True` (caught); decimal/octal/hex IP forms are neutralized because `getaddrinfo` output is canonical and `ipaddress` rejects non-dotted-quad strings. **Residual gaps:** 6to4 `2002::/16` passes all property checks; URL-parsing hardening (userinfo, port policy) and no-connection-pooling are unstated | **Partial — gaps** → finding F-03 (minor) |
| TM-IH-21 | Test call as an SSRF vector (engineer-directed requests) | B1 testCall | L/M | Test call runs the **identical** pipeline (§3.2/§7): same SSRF guard, registered-host pinning, rate limit; role-gated (`manageIntegrationSystem`) and audited; Lambda has no VPC, so the blast radius is public internet + metadata (blocked) — inherent to the onboarding feature | **Yes (accepted)** |
| TM-IH-22 | `callbackId` injection — an http-mode caller passes a `callbackId` to complete someone else's durable wait | B2 → §4.5 | L/H | The correlation row's `mode` comes from `hub_caller` **at invoke time**, not from the request (§2.2), so an http-mode caller's `callbackId` is never used for durable completion; durable IAM grants arrive with change 6 | **Yes by construction — but the design never states the rule explicitly** → finding F-06 (minor clarification) |
| TM-IH-23 | Queue transport as a payload-exfiltration path (destination = arbitrary registry data) | B4 queue | L/H | Design says destinations are "audited registry data" — audited yes, but **validated and IAM-scoped: no** (see TM-IH-06) | **No — gap** → finding F-02 (major) |
| TM-IH-24 | OAuth-bearer callback verification calls an unspecified token endpoint — potential unguarded outbound call | B3 | L/M | §4.2 step 2: "verify the bearer against the entry's configured token endpoint" — the endpoint's origin, and whether that call passes the SSRF guard, are unstated | **No — gap** → finding F-04 (minor) |
| TM-IH-25 | Mass assignment via TMF PATCH (e.g. injecting `version`, `healthStatus`, `id`) | B1 PATCH | M/M | `application/merge-patch+json` against a **closed allow-list**; unknown key → `400`; `null` rejected; arrays replaced wholesale (§1 contract) | **Yes** — verify the allow-list excludes read-only fields in code review |
| TM-IH-26 | Prompt injection via tool outputs / uploaded documents; agent tool overreach | Future agent | — | No agent in this change. The future onboarding agent's only write path is `POST /mapping {status: proposed}`; proposals are inert until a human activates them (D7). Uploaded OpenAPI is untrusted content for that future agent — flag for the agent change | **Yes for this change; carry forward** |
| TM-IH-27 | IDOR — a PM sees only assigned customers | Hub APIs | — | The hub holds no customer-scoped data (platform configuration); PM scoping is enforced elsewhere (Verified Permissions, project-management). The hub's exposure of configuration to non-engineers is TM-IH-04/F-01 | **N/A here; F-01** |
| TM-IH-28 | DLQ replay / redelivery safety | Delivery sweeper, callbacks | M/M | The hub has no DLQ (no bus). Redelivery safety: receiver conditional write (`state='pending'`) is the single completion point; sweeper retries resend the **same** `confirmationId` body; callers dedupe on `externalRef` (guarded transition, ADR-0011); invoke idempotency gateway prevents double target calls | **Yes** (D3/D5) |

## 4. Galaxy-specific checks (AGENTS.md §8.6)

| Check | Result |
|---|---|
| **SSRF via registry URLs** — allowlist; block private, link-local, metadata ranges | **Mostly yes.** Registered-host pinning in both modes, full range validation, pinning transport closes rebinding, redirects not followed, metadata address covered. Gaps: 6to4 prefix, URL-parsing hardening, pooling note → F-03. |
| **Callback spoofing** — HMAC or OAuth, replay protection | **Yes.** Canonical string `<timestamp>.<raw body>`, constant-time compare, 5-min window, per-system secrets (a compromised registry secret cannot forge caller completions and vice versa, §8.3), exactly-once state machine neutralizes in-window replay. Key rotation: the receiver fetches the secret per call (no cache), so Secrets Manager rotation propagates — no design gap. OAuth leg needs the F-04 clarification. |
| **IDOR** — PM sees only assigned customers | **N/A for data** (no customer-scoped data in the hub); the configuration-exposure analogue is F-01. |
| **Prompt injection / agent tool overreach** | **Yes for this change** (no agents; proposed→human-activated gate). Carry forward to the agent change: uploaded OpenAPI + tool outputs are untrusted; agents get no direct DB access (MCP-only). |
| **Secrets in step results, logs, events** | **Yes.** No step results and no events exist in the hub; `assert_no_secrets` on logs and idempotency-stored responses; correlation-store results are business data under TTL, never logged in full. |
| **Mass assignment in TMF PATCH** | **Yes** (closed allow-list, contract §1); verify in code review. |
| **DLQ replay safety (idempotency)** | **Yes** (TM-IH-28). |
| **AuthN on every route incl. callbacks/simulators** | **Yes** — no anonymous endpoints (D11); the stub target is test-scoped with its own secret. |
| **Least-privilege IAM** | **Partial** — §8.2 is otherwise sound (scoped `GetSecretValue`, explicit receiver-secret ARNs, S3 without ListBucket, sweeper-scoped grants), but the queue transport's SQS/EventBridge grants are missing entirely → F-02. Run `cdk synth` + cdk-nag at review stage. |
| **Dependency audits** | Deferred to code review (`uvx pip-audit` — note jsonata-python is a new dependency; `npm audit` N/A, no new TS deps). |

## 5. Findings and required fixes

> **Status (cycle-1 re-run):** all eight findings below are **RESOLVED** —
> verified fixed in design.md + contract at commit `e3cd85d`; see §7. The
> table is kept as the original record.

| ID | Severity | Owner | Finding | Required fix |
|---|---|---|---|---|
| **F-01** (TM-IH-04/12) | **major** | technical-designer | Management **reads are auth-only** (D11), and the hub API audience includes the PKCE client used by the Project Portal — a customer project manager can list/read every registry entry (internal system endpoints, auth config, secret ARNs, operation paths) and every mapping (payload shapes). This contradicts the spirit of AGENTS.md §8.6 least privilege for a component whose data is internal platform configuration. | Gate management reads with a Cedar read action (e.g. `viewIntegrationSystem`/`viewMapping`, granted to integrationEngineer + admin + internal roles, **not** customerProjectManager), or restrict the hub API's audience/role claim so portal tokens are rejected. If auth-only reads are kept deliberately, record the acceptance and rationale in the design's Security section — but given secret ARNs and internal endpoints are exposed, a read gate is the expected outcome. |
| **F-02** (TM-IH-06/23) | **major** | technical-designer | The **queue transport** (in scope: spec scenario "Queue transport delivers the message") delivers mapped payloads to `queue.destination` — free-form registry data ("SQS queue URL or EventBridge event bus name") — but §8.2 specifies **no SQS/EventBridge IAM grants** for the router, and no save-time validation of the destination. Either the transport cannot work (missing grant) or the grant is unspecified (unbounded exfiltration target: any queue/bus the role can reach). | Apply the D12 pattern: (1) validate `queue.destination` at save time against a strict pattern pinned to this account/region (e.g. `arn:aws:sqs:us-east-2:<acct>:galaxy-*` / bus name `galaxy-*`), rejecting anything else with `400 InvalidInput`; (2) scope the router's `sqs:SendMessage` / `events:PutEvents` grants to exactly those ARNs/patterns in §8.2; (3) add the destination-shape rule to the contract's `queue` schema description. |
| **F-03** (TM-IH-20) | minor | technical-designer (design note) → backend-developer (implementation) | SSRF transport residuals: (a) 6to4 `2002::/16` passes every `ipaddress` property check (verified); (b) URL-parsing hardening unstated — `baseUrl` with userinfo (`https://user:pass@host`) or arbitrary ports; (c) nothing forbids connection pooling across calls, which would reuse a socket past its validation. | Add to §5: (a) explicit deny prefixes `2002::/16` (and re-verify IPv4-mapped/NAT64 behavior on the pinned Python 3.13 — verified on 3.9 here: mapped→private, NAT64→reserved); (b) reject userinfo in `baseUrl`, restrict ports to 443 unless an explicit allow-list says otherwise, normalize/IDN-handle the host; (c) state that every call resolves and pins fresh — no connection reuse across validations. |
| **F-04** (TM-IH-24) | minor | technical-designer | The OAuth-bearer callback leg verifies "against the entry's configured token endpoint" — the endpoint's origin is unspecified, and an unguarded outbound call to registry data would be an SSRF vector. | Pin the rule: the token/introspection endpoint must be the entry's registered host (or pass through the SSRF guard like every other outbound call); state it in §4.2 and the contract's `receiveCallback` description. |
| **F-05** (TM-IH-16) | minor | technical-designer (design) → backend-developer (implementation) | OpenAPI upload: no size cap, `yaml.safe_load` is vulnerable to alias-expansion bombs, and `GET …/content` serves stored untrusted bytes with unspecified content type. | Add to §7: upload size cap (e.g. 2 MB → `400`), reject/reject-limit YAML aliases and excessive depth (or parse with a guard), store and serve with an explicit content type + `X-Content-Type-Options: nosniff` (never `text/html`). |
| **F-06** (TM-IH-22) | minor | technical-designer | `callbackId` handling for non-durable callers is safe by construction (mode comes from `hub_caller`, §2.2) but the design never states the rule — an implementer could route on the request field instead. | State explicitly in §3.2/§4.5: `callbackId` is honored **only** when the caller's `hub_caller.mode='durable'`; for http-mode callers it is rejected (`400`) or ignored, and the correlation row's mode always comes from `hub_caller`. |
| **F-07** (TM-IH-15) | minor | technical-designer (design) → devops-engineer (CDK) | No throttling on the public API: the callback receiver performs a DSQL lookup before auth, so unauthenticated floods convert directly into DSQL reads/cost; the management API likewise has no inbound limit. | Specify API Gateway stage/route throttling (default + per-route limits on `/callbacks/*` and the management API) in §8.1/§8.4; cdk-nag-clean. |
| **F-08** (TM-IH-10) | minor | technical-designer | Test calls (which exercise the outbound path with an engineer's principal) are not part of any audit trail — only registry versions are. | Record test calls in the audit trail (actor, systemId, operation, outcome code) — a structured log + metric is sufficient at showcase scale; state where in §7. |

### Mitigations verified as sufficient (no action)

- Exactly-once callback completion and replay neutrality (D3, §4.1/§4.3).
- Idempotency: principal-scoped gateway, failed-results-don't-consume-key, key forwarded to target (D5, §3.3).
- Secrets: ARN-only, inline rejection, two-namespace scoped grants, distinct inbound/outbound legs, `assert_no_secrets`, no events/step results (D12, §8.3).
- JSONata sandbox: pure evaluation, guardrails, compile validation, human activation gate (D7, §3.6).
- SSRF core: pinning transport, registered-host rule in both modes, no redirects, per-call re-resolution (D8, §5).
- PATCH mass-assignment closed allow-list (contract §1).
- `hub_caller` deploy-time-only (no runtime redirect surface, §2.1).
- Delivery sweeper bounded backoff + caller-side dedupe (§4.4, ADR-0011).

## 6. Verdict

**PASS** (cycle-1 re-run, 2026-12-07). All eight findings F-01…F-08 are
verified fixed in the design + contract text at commit `e3cd85d` (§7).
The two majors (F-01 management-read authorization, F-02 queue transport)
and the six minors are closed; the three challengeable choices recorded in
board decision m-0323 are ruled on in §7.3. Implementation-level items
(backend-developer: SSRF transport hardening, upload guards, queue-destination
validation; devops-engineer: §8.5 throttling in CDK) carry into build via the
§10 traceability hooks the design revision added.

---

## 7. Cycle-1 verification (2026-12-07, re-run)

Fixes verified in the artifact text at commit `e3cd85d` (design.md +
contracts/openapi/integration-hub.yaml), not just the board answers. Line
numbers are from that commit.

### 7.1 Per-finding verification

| Finding | Verified | Evidence (design.md / contract) |
|---|---|---|
| **F-01** (major) management reads auth-only | **Yes** | Design: D11 (lines 203–211) adds two Cedar **read** actions `viewIntegrationSystem` (registry, versions, OpenAPI descriptions) and `viewMapping` (mappings), granted to integrationEngineer + admin, **not** customerProjectManager; reads fail closed (deny 403, VP error 503). Route tables §1 (919–921) and §3.1 (1196–1198) gate every read; §8.1 Identity stack (1727) seeds the grants additively. Contract: info-level authorization paragraph (57–62) + every read operation description — `listIntegrationSystem` (127), `getIntegrationSystem` (359), `listIntegrationSystemVersions`, `listMapping` (641–642), `getMapping` (794), `listOpenApiDescription` (1071), `getOpenApiDescription` (1218), `getOpenApiDescriptionContent` (1263–1264). Spec-compatible: the spec's 403 scenario covers create/update/delete only. |
| **F-02** (major) queue destination unvalidated, no IAM grants | **Yes** | Design §3.5 (1345–1360): `queue.destination` save-time validated against the account/region-pinned `galaxy-*` pattern — SQS queue ARN `arn:aws:sqs:us-east-2:<acct>:galaxy-*` (queue URL rejected; hub derives the URL), EventBridge bus name `galaxy-*`, else `400 InvalidInput`. §8.2 (1743–1746): router grants `sqs:SendMessage` on `arn:aws:sqs:us-east-2:<acct>:galaxy-*` and `events:PutEvents` on `arn:aws:events:us-east-2:<acct>:event-bus/galaxy-*` — exactly the validated destinations. Contract `QueueConfig` (2318, 2332–2333) carries the shape rule. Test hook: §10 (1866) queue-destination validation unit tests. |
| **F-03** SSRF residuals (6to4, userinfo/port, pooling) | **Yes** | Design §5: step 1 "Parse + scheme" (1604–1606) rejects userinfo and any port other than 443, normalizes/IDNA-encodes the host; step 4 (1625) adds the explicit deny prefix `2002::/16` (6to4) with a note to re-verify IPv4-mapped/NAT64 on pinned Python 3.13; step 6 (1640–1644) states **no connection reuse across validations** — every call resolves and pins fresh, no pooling/keep-alive/socket reuse. Test hook: §10 (1869) 6to4 + userinfo/port cases. |
| **F-04** OAuth token endpoint origin | **Yes** | Design: §1 conditional requirements (957–959) — `oauth-bearer` requires `tokenUrl`; §4.2 (1467) the introspection endpoint is `callback.tokenUrl`, required at save time; §5 (1651–1654) both `auth.tokenUrl` and `callback.tokenUrl` pinned to the entry's registered `baseUrl` host (save-time reject + per-call re-check) and fetched through the SSRF guard. Contract: `receiveCallback` OAuth bullet (1619–1627), `callbackOAuth` security scheme (1821–1830), `SystemCallback.tokenUrl` (2233–2252, required for oauth-bearer, pinned + SSRF-guarded). |
| **F-05** OpenAPI upload abuse | **Yes** | Design §7 (1682–1699): content over **1 MiB** (contract `maxLength: 1048576`) rejected `400` **before** parsing; parser wrapped with alias-count + nesting-depth guards (billion-laughs → `400 InvalidOpenApiDescription`, never expanded); retrieval serves the upload format's explicit content type (never `text/html`) + `X-Content-Type-Options: nosniff`. Contract: cap description (1131), `getOpenApiDescriptionContent` 200 response declares `X-Content-Type-Options: const: nosniff` (1267–1282), `maxLength: 1048576` (2767). Test hook: §10 (1868) oversize + alias-bomb unit tests. |
| **F-06** `callbackId` routing rule | **Yes** | Design §3.2 step 11 (1256–1266): `callbackId` honored **only** when the caller's `hub_caller` row has `mode='durable'` (resolved at step 2); for http-mode callers it is **ignored** — logged as warning `callbackId-ignored-http-caller`, never stored, never used for routing or durable completion; the correlation row's mode **always** comes from `hub_caller` at invoke time. §4.5 (1556–1560) restates: the hub routes on `hub_caller.mode`, never on the request. Contract: `invoke` description (1425–1431) + `InvokeRequest.callbackId` (2814–2826) carry the same rule. |
| **F-07** no API Gateway throttling | **Yes** | Design §8.5 (1795–1816): stage default 100 rps / 200 burst; per-route `POST /callbacks/{systemId}` 20/40, `/invoke` + `/poll` 50/100, management routes 50/100; CDK `throttle` on routes + stage default, cdk-nag clean; implementation owner devops-engineer. §8.1 IntegrationHub row (1728) references §8.5; error model (185) notes throttled calls are retryable. Lookup-before-auth ordering deliberately kept (HMAC needs the per-entry secret); throttling caps the unauthenticated DSQL-read cost. |
| **F-08** test calls unaudited | **Yes** | Design §7 (1710–1713): every test call writes an audit record — actor (user sub), systemId, operation, outcome, correlation id — as structured log record (`event: hub.testCall`) + `HubTestCall` CloudWatch metric (dimensions: systemId, outcome). Contract: `createTestCall` description (1328) states the same. Test hook: §10 (1868) test-call audit-record assertion. |

### 7.2 Board thread status

Threads m-0307…m-0314 (one per finding) each carry the technical-designer's
fix reply (m-0315…m-0322, commit `e3cd85d`); each is verified above and
resolved in-thread. Decision m-0323 records the three challengeable choices
(§7.3).

### 7.3 Rulings on the m-0323 challengeable choices

1. **F-01 — read-gate design (Cedar read actions vs audience restriction):
   ACCEPT.** Audience restriction would break the invoke/poll seam (they share
   the API and the audience must include the caller client ids); a role-based
   Cedar read gate is the precise instrument, fails closed like commands, and
   is spec-compatible (the spec's 403 scenario covers create/update/delete
   only — no scenario mandates open reads).
2. **F-02 — ARN-only queue destinations: ACCEPT.** Narrowing the previously
   free-form `queue.destination` costs nothing (the contract is unbuilt —
   v1.0.0, this change) and converts an unbounded exfiltration target into a
   namespace-bounded, IAM-scoped one. The hub deriving the queue URL from the
   ARN removes the URL/ARN ambiguity.
3. **F-06 — ignore vs 400 for http-mode `callbackId`: ACCEPT.** The delivered
   seam maps any HTTPError to retryable, so a `400` on a permanent
   caller-side fault would surface as an infinitely retried HTTP error.
   Ignoring with a warning log neutralizes the injection by construction
   (the correlation row's mode always comes from `hub_caller`), and the
   warning gives operations the signal without breaking the caller.

### 7.4 Carry-forward into build (not blockers)

- backend-developer: SSRF transport hardening (§5 steps 1/4/6), upload guards
  (§7), queue-destination validation (§3.5), `callbackId` rule (§3.2 step 11)
  — each pinned by the §10 traceability hooks.
- devops-engineer: §8.5 API Gateway throttling in CDK (cdk-nag clean).
- Code review (review-security, code stage) re-checks: no JWT fallback on the
  callback receiver (TM-IH-03), PATCH allow-list excludes read-only fields
  (TM-IH-25), JSONata timeout preemption (TM-IH-08/17), and the §8.2 grants
  match §3.5's validated patterns exactly.

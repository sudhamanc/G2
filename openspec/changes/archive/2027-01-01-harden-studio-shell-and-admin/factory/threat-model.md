# Threat model — harden-studio-shell-and-admin

| Field | Value |
|---|---|
| Change | `harden-studio-shell-and-admin` (roadmap row 15) |
| Stage | `threat-model` (after detailed design) |
| Author | `security-reviewer` |
| Date | 2027-01-01 (round 1); 2027-01-01 (round 2 re-review) |
| Verdict | **PASS** (round 2) — TM-1 and TM-2 verified fixed in the revised `design.md`; TM-3 remains an accepted residual with an owner; no new major threat |

**Round history.** Round 1 returned `CHANGES_REQUESTED` for TM-1 (major, owner
`technical-designer`) with TM-2 and TM-3 as advisory minors. Round 2 re-ran the model against the
revised `design.md` (Seed reality, Seed task — `admin` system role, Task-level plan, Sign-out cache
reset / `SessionCacheReset`, Data ownership, Risks, Migration Plan, Open Questions) and verified
both fixes against the delivered code (see §10).

## 1. Scope, inputs and method

Inputs read for this model (the design is the subject of the review):

- `proposal.md`, `design.md` (HLD + `## Detailed design`, round-2 revised), `specs/studio/spec.md`
  (delta), `openspec/specs/studio/spec.md`, `openspec/specs/identity-access/spec.md`,
  `openspec/specs/model-registry/spec.md`.
- Consumed-unchanged contracts: `contracts/openapi/identity-access.yaml`,
  `contracts/openapi/model-registry.yaml`.
- Delivered client/shell: `apps/studio/src/lib/roles.ts`, `apps/studio/src/components/RoleGate.tsx`,
  `apps/studio/src/lib/api/clients.tsx`, `apps/studio/src/lib/api/errors.ts`,
  `apps/studio/src/lib/auth/config.ts`, `apps/studio/src/lib/auth/AuthProvider.tsx`,
  `apps/studio/src/App.tsx`, `apps/studio/vite.proxy.ts`, `apps/studio/vite.config.ts`,
  installed `@tanstack/query-core` 5.108.9 (`QueryClient.clear`).
- Delivered components and infra: `services/identity-access/src/identity_access/roles.py`,
  `audit_entries.py`; `services/model-registry/src/model_registry/domain.py`, `profiles.py`,
  `bindings.py`, `events.py`; `infra/lib/identity-stack.ts`, `infra/lib/model-registry-stack.ts`,
  `infra/lib/web-hosting-stack.ts`, `infra/bin/galaxy.ts`;
  `infra/lambda/migrations/src/galaxy_migrations/sql/0001_identity_role.sql`;
  `infra/lambda/seed/src/galaxy_seed/seed.py`, `store.py`; per-component seed handlers
  (`infra/lambda/{order-operations,event-hub,product-catalog,service-catalog}-seed`).
- ADRs: 0048 (same-origin CloudFront hosting), 0051 (group administration / PM oversight),
  0024 (decision-time supervision context), 0021 / 0022 (component-owned, append-only audit).
- Board threads: `m-5496` (TM-1 challenge, `technical-designer` reply `m-5510`), `m-5495` (TM-2
  advisory, reply `m-5511`), `m-5497` (TM-3 advisory).

Not part of this change: services, contracts, events, data model, simulators, agents, MCP tools,
shared packages (`packages/ui-kit`, `packages/api-clients`), `package.json`/lockfiles, and any new
AWS resource. The infrastructure work is additive and write-scope-granted: the deferred CloudFront
forwarding lines (D8) and the dev-seed task that marks the `admin` role a system role (TM-1;
`infra/lambda/seed/**`). The attack surface for this change is therefore: (a) the Studio SPA and
its client-side role gate, (b) the delivered APIs the screens now call, (c) the CloudFront edge and
its deferred forwarding, (d) the local dev proxy, and (e) the additive dev-seed change (one
`identity_role` row) — see T9 and V-17.

## 2. Assets and data classification

| Asset | Location | Classification | Touched by this change? | Notes |
|---|---|---|---|---|
| Model profile configuration (provider, baseUrl, modelId, authType, secretReference, timeout, maxTokens, fallback, state) | `model_registry_profile` (DSQL), read via `GET /modelProfile` | Internal / confidential configuration | Read + written via API | `secretReference` is a pointer (ARN/name under `galaxy-model-`), never a credential value. Exposes internal provider topology and secret names to any authenticated reader (see TM-3). |
| Agent-to-profile bindings (agent name, profile name) | `model_registry_binding` | Internal | Read + written via API | Determines each agent's runtime model; rebind is the showcase's Act 5. |
| Role records (name, description, isSystem) | `identity_role` (DSQL) | Internal, integrity-critical | Read + written via API | Role name is 1:1 with a Cognito group and with Cedar role strings (`principal.roles`). Integrity of the name is security-relevant (see TM-1). |
| Platform audit entries (actor sub, actor kind, action, target, outcome, correlation id, timestamp) | `identity_audit_entry` (append-only) | Internal audit data | Read-only | No customer content; actor is an internal `sub`. |
| Model-registry audit entries (actor, action, target, changed field old/new, correlation id, time) | `model_registry_audit` (append-only) | Internal audit data | Read-only | Changed-field values include secret **references**, never credential values. |
| Cognito access/ID/refresh tokens, `cognito:groups` claim | Browser memory only (delivered `AuthProvider`) | Credential | Used unchanged | Never `localStorage`/`sessionStorage`; only the PKCE verifier/state uses `sessionStorage`. |
| Model API credentials under the `galaxy-model-` prefix | AWS Secrets Manager | **High / secret** | **Not touched** | Studio never reads Secrets Manager and never receives a credential value. The only value-touching path is the admin-gated connectivity probe inside the Lambda. |
| `window.__GALAXY_CONFIG__` / `runtime-config.js` | S3 → CloudFront (public) | Public identifiers | Address added by deferred task | `VITE_MODEL_REGISTRY_API_BASE_URL: '/'` only; no secret. |
| Query cache (roles, profiles, bindings, audit rows) | Browser memory (TanStack Query) | Internal | New data cached | In-memory only; cleared on a 403 by the screen; see TM-2 for sign-out. |
| Idempotency keys | Component state from `crypto.randomUUID()` | Non-sensitive | New | Per submission; not persisted or logged. |
| Customer data, order data, payment/health data | — | — | **Not touched** | No customer-scoped resource or flow is added or modified. |

Data classification for everything this change handles is **internal**; the only high-sensitivity
asset on the boundary is the `galaxy-model-*` credential value, which never crosses into Studio.

## 3. Trust boundaries and entry points

### Trust boundaries

| ID | Boundary | What is trusted / untrusted | Control |
|---|---|---|---|
| B1 | Browser (untrusted) ↔ CloudFront edge (Studio SPA assets + `runtime-config.js`) | SPA code and the client-side role gate are **untrusted**; the token claim is an affordance only. | TLS, WAF web ACL, CSP (`script-src 'self'`, `connect-src 'self' <cognito>`), no `localStorage`. |
| B2 | Browser ↔ CloudFront same-origin `/tmf-api/*` → API Gateway HTTP API → component Lambda | Every request is hostile until validated. | HTTPS_ONLY, `CACHING_DISABLED` API behaviors, handler-side JWT verification, per-request Cedar decision. |
| B3 | Lambda ↔ Verified Permissions (policy decision) | Policy service is the enforcement; **fail closed**. | One `authorize()` per request: deny → 403, outage → 503. |
| B4 | Lambda ↔ Aurora DSQL | Parameterized SQL only. | Delivered write transactions (change + audit + outbox in one transaction). |
| B5 | model-registry Lambda ↔ Secrets Manager (`galaxy-model-*`) and outbound HTTPS to the model provider (connectivity probe) | **Not crossed by Studio.** | IAM scope to `galaxy-model-*`; SSRF guard before any socket connect; probe admin-only. |
| B6 | model-registry Lambda ↔ event-hub publish → EventBridge | Studio emits/consumes no events. | Outbox in the same transaction; publish after commit; sweeper recovers. |
| B7 | Local dev: browser ↔ Vite dev server `127.0.0.1:5174` ↔ guarded dev proxy ↔ dev model-registry API | Dev-only; loopback; explicit env target. | Guarded target (https, `execute-api.us-east-2.amazonaws.com`, no userinfo/path/query/hash), not in the bundle, `secure: true`. |
| B8 | Deployment pipeline → S3 bundle + `runtime-config.js` → CloudFront; infra edits | Deployer-controlled. | Only the additive deferred forwarding lines (D8); no new origin, CSP entry, IAM, secret or resource. |

### Entry points

| Entry point | Type | Reaches | Authentication / authorization (delivered, unchanged) | Change's role |
|---|---|---|---|---|
| `/admin/roles`, `/admin/model-registry`, `/admin/audit` | SPA routes (public static addresses) | No server data by itself | Client `RoleGate [admin]`; **not** the control | New routes; the gate issues zero requests on a miss. |
| `GET /role`, `GET /role/{id}`, `POST /role`, `PATCH /role/{id}` | identity-access API | `identity_role`, `identity_audit_entry` | JWT + Cedar `manageIdentity` (admin-only via `adminFullAccess`) | Consumed. `POST`/`PATCH` require `Idempotency-Key`; `PATCH` allowlist `{name (non-system), description}`. |
| `GET /auditEntry`, `GET /auditEntry/{id}` | identity-access API | `identity_audit_entry` | JWT + Cedar `readAudit` (admin-only) | Consumed (read-only). |
| `GET /modelProfile`, `POST /modelProfile`, `PATCH /modelProfile/{id}` | model-registry API | `model_registry_profile`, audit, outbox | JWT + Cedar `readModelRegistry` (any authenticated) / `manageModelProfile` (admin-only) | Consumed. |
| `POST /modelProfile/{id}/activate`, `/deactivate` | model-registry API | profile state | `manageModelProfile` (admin-only) | Consumed; `Idempotency-Key`; confirmed in UI. |
| `POST /modelProfile/{id}/test` | model-registry API | outbound probe to `baseUrl`, credential from Secrets Manager | JWT + Cedar `testModelProfile` (admin-only) | Consumed; **no** `Idempotency-Key` (read-only probe, spec-mandated). |
| `GET /agentModelBinding`, `POST /agentModelBinding`, `PATCH /agentModelBinding/{id}` | model-registry API | `model_registry_binding` | `readModelRegistry` / `manageAgentModelBinding` (admin-only) | Consumed. |
| `GET /registryAuditEntry` | model-registry API | `model_registry_audit` | JWT + Cedar `readModelRegistryAudit` (admin-only) | Consumed (read-only). |
| CloudFront behavior `/tmf-api/modelRegistryManagement/*` | Edge forwarding | model-registry API | Same as B2 | **Deferred** (D8): Studio pick only, no cache, no rewrite. |
| `GALAXY_MODEL_REGISTRY_PROXY_TARGET` + Vite proxy `/tmf-api/modelRegistryManagement` | Local dev tooling | dev model-registry API | Dev-time guard only | New (D7); dev-server only, never built. |
| `VITE_MODEL_REGISTRY_API_BASE_URL` (build env, overridden by `runtime-config.js`) | Client configuration | Where the SPA sends model-registry calls | CSP `connect-src 'self'` bounds the browser | New (D6/D8); empty/`/` = same-origin. |
| Inbound callbacks / webhooks / queue consumers / scheduled jobs | — | — | — | **None added.** Studio emits and consumes no events and runs no background job. |
| MCP tools / AI agents / AgentCore Gateway | — | — | — | **None added or changed.** Studio has no agent chat. |
| Simulators | — | — | — | **None touched.** |

## 4. STRIDE threat table

Likelihood/impact is rated for the dev/showcase environment (the only environment this platform
runs in). "Covered" = the design already states the mitigation at the cited location.

| ID | STRIDE | Threat | Affected element | Likelihood / impact | Required mitigation | Covered by design? (where) |
|---|---|---|---|---|---|---|
| S1 | Spoofing | Non-admin bypasses the client gate (edits JS, sets the claim, or calls the API directly) to reach admin screens | Studio SPA, `RoleGate`, API calls | Medium / Low | Gate is affordance only; API authorizes every request (Cedar, fail closed); a 403 renders access refused, clears cached data and applies no change; gate miss issues zero requests | **Yes** — design D1/D2, HLD Security, LLD Security & IAM; `RoleGate.tsx:22-33` never mounts children |
| S2 | Spoofing | Forged or replayed JWT / M2M token used against the APIs | API Gateway → Lambda | Low / High | Handler-side JWT verification (RS256/JWKS, issuer, audience, expiry, `token_use=access`); admin actions are User-only (`adminFullAccess` requires `principal is User`), M2M has no permit → 403 | **Yes** — design Security (trust boundary 3), Integration; delivered, unchanged |
| S3 | Spoofing | CSRF: a foreign site drives admin commands through the signed-in browser | Browser → APIs | Low / High | Tokens are Authorization Bearer in memory (no ambient cookie credential), same-origin CloudFront, no CORS headers, `frame-ancestors 'none'`, WAF | **Yes** — design Integration (no CORS, tokens in memory), Security |
| S4 | Spoofing | Dev proxy pointed at an attacker-controlled host sends the dev bearer token there | `vite.config.ts`, `vite.proxy.ts` | Low / Low (dev-only, loopback) | Guard: https only, `execute-api.us-east-2.amazonaws.com` host, no userinfo/path/query/hash, refuses to start on bad value, no raw value echoed, dev-only and not in the bundle, loopback bind | **Yes** — design D7, Integration › Dev proxy, Security; residual accepted (see §8 R3) |
| S5 | Spoofing | MITM / downgrade of API traffic | API base URL, proxy, edge | Low / High | CloudFront `HTTPS_ONLY`/`REDIRECT_TO_HTTPS`, `secure: true` on the proxy, TLS to API Gateway; CSP `connect-src 'self'` blocks a rogue runtime-config origin | **Yes** — design Integration, Security; `web-hosting-stack.ts:181-195,223-224` |
| T1 | Tampering | Non-admin creates or edits a role | `POST/PATCH /role` | Low / High | Cedar `manageIdentity` (admin-only) before any work; no state change on 403; audit row in the same transaction | **Yes** — design HLD Security; `roles.py:122-185` |
| T2 | Tampering | Mass assignment on role PATCH (`isSystem`, `id`, `href`, timestamps) | `PATCH /role/{id}` | Low / High | Server allowlist `{name (non-system), description}`; the form never sends `isSystem`; `RoleUpdate` contract has only `name`/`description` | **Yes** — design Role definitions screen, Security; `roles.py:192-204`, `identity-access.yaml:2141-2149` |
| T3 | Tampering / DoS | Renaming a platform role **record** renames its backing Cognito group, removing the group claim from members and locking out admins | `identity_role` ↔ Cognito group, `adminFullAccess` | Medium / High (was TM-1) | Platform/Cedar roles must not be renamable: seed the `admin` role as a system role, refuse rename of platform role names server-side (follow-up), keep the system-role name read-only | **Yes (round 2)** — design now seeds `admin` with `is_system = true`, states it is never created from the screen (Seed reality, Configuration › Seed task — `admin` system role, Role definitions screen note), keeps the system-role name read-only, records the follow-up `identity-access` hardening for `solution-architect` and the out-of-band recovery; non-admin platform role names recorded as residual r6 (§8). **TM-1 resolved.** |
| T4 | Tampering | Non-admin mutates a model profile or binding | `POST/PATCH /modelProfile`, `/agentModelBinding`, activate/deactivate | Low / High | Cedar `manageModelProfile` / `manageAgentModelBinding` (admin-only) before any work; no side effect on 403 | **Yes** — design Security; `profiles.py:128-140,208,301,389,464,527-543`, `bindings.py:87-112` |
| T5 | Tampering | Mass assignment on profile PATCH (`name`, `state`, extra keys) | `PATCH /modelProfile/{id}` | Low / Medium | `ModelProfileUpdate` `extra="forbid"` + immutable `name`/`state`; form omits them; state only via activate/deactivate | **Yes** — design Model registry screen, Security; `profiles.py:96-120`, `domain.py:305`, `model-registry.yaml:1438-1470` |
| T6 | Tampering | Idempotency-key mishandling applies a command twice or replays an old submission | Command hooks, server idempotency gate | Low / Medium | One key per submission, reused on retry, new key on edit, cleared on success/400/409; server gate principal-scoped returns the original result; failed command does not consume the key | **Yes** — design D5, Command idempotency lifecycle; `galaxy_common/idempotency.py:155-158` |
| T7 | Tampering | Deferred forwarding lines mis-wired: wrong API endpoint, over-broad path, or the model-registry prefix added to the Portal | `web-hosting-stack.ts`, `galaxy.ts` | Low / High | Prefix exactly `/tmf-api/modelRegistryManagement/*`; Studio pick only; Portal pick unchanged (3); endpoint is `modelRegistry.apiEndpoint`; infra tests assert; no new origin/CSP/resource | **Yes** — design D8, Configuration › Deferred hosting task (review-focus V-14) |
| T8 | Tampering | Admin (compromised session) repoints a profile's `baseUrl` to an attacker host, sending prompts/data and the model credential there | `model_registry_profile.baseUrl`, connectivity probe, agent resolution | Low / High (requires admin) | Admin-only (Cedar), audited with changed fields + event, credential stays in Secrets Manager; the probe is SSRF-guarded before any socket connect; the change is the intended BYO-model capability | **Yes** — design Security, Risks; `domain.py:222-270,476-560,617-740`; residual recovery is the audit trail (accepted) |
| T9 | Tampering | The additive dev-seed change writes a privileged role row or, with the existing-row correction, alters a role the operator did not intend | `infra/lambda/seed/src/galaxy_seed/{seed,store}.py`, `identity_role` | Low / Medium | Additive, idempotent, parameterized: `get_or_create_role('admin', description, is_system=True)` (insert only when absent) and, if taken, a single `UPDATE identity_role SET is_system = true, description = %s WHERE name = %s AND is_system = false` scoped to `name = 'admin'`; no new Cognito group (the `admin` group is declared by Identity), no user-role row, no resource, no IAM/secret; test asserts `is_system = True`, canonical description, one row on re-run and the correction; runbook records the one-off fix and the out-of-band recovery | **Yes (round 2)** — design Configuration › Seed task — `admin` system role, Task-level plan, Migration Plan; `store.py:137-157` (insert-only get-or-create); `identity-stack.ts:178-183` (group declared); review-focus V-17 |
| R1 | Repudiation | An admin changes a role/profile/binding and denies it | Change + audit write path | Low / Medium | Append-only audit row (old/new changed fields, actor, correlation id) written in the same DSQL transaction; registry event in the outbox | **Yes** — design Data ownership; delivered, unchanged (ADR-0021/0022) |
| R2 | Repudiation | Studio forges or edits audit rows | `identity_audit_entry`, `model_registry_audit` | Low / Medium | Studio consumes read operations only; audit collections are append-only and component-owned | **Yes** — design Data ownership (ADR-0022) |
| R3 | Repudiation | A connectivity result is attributed to the wrong profile/time | Connectivity result region | Low / Low | Result names the tested profile and `testedAt`; previous result cleared on a new test; no stored configuration change | **Yes** — design Connectivity test |
| I1 | Information disclosure | Credential value leaks via response, error, audit row, log or rendered text | Profile form, responses, audit, UI | Low / High | Server accepts only `galaxy-model-` references (`validate_secret_reference`), never echoes the submitted value, never returns a value; audit holds reference ids only; the screen has no credential field and never reads Secrets Manager; the probe returns status/reason only | **Yes** — design Secret references only, Security, spec scenarios; `domain.py:274-299`; verified |
| I2 | Information disclosure | **Non-admin** authenticated caller reads model profiles/bindings directly from the delivered API (provider, baseUrl, modelId, secretReference) | `GET /modelProfile`, `GET /agentModelBinding` | Medium / Medium | UI-only narrowing; delivered `readModelRegistry` permit allows authenticated reads per the model-registry spec; internal config only, no credential value; recorded residual | **Partially / recorded (unchanged round 2)** — design D3, Risks/Trade-offs, Security; **TM-3** (accepted residual, owner `solution-architect`; §8 R1) |
| I3 | Information disclosure | XSS via server-returned text (reason, message, correlation id, actor, action, target, changed-field values) | All three screens, banners, dialogs, detail read | Low / High | React text nodes only; no `dangerouslySetInnerHTML`; no `href`/URL built from server text; CSP `script-src 'self'` | **Yes** — design Rendering conventions, Security (review-focus V-2) |
| I4 | Information disclosure | Tokens or claims in browser storage or logs | Auth layer, new modules | Low / High | Tokens in memory only; only the PKCE verifier/state in `sessionStorage`; no log statement carries tokens, claims, secret references or response bodies | **Yes** — design Security, Data ownership; delivered `AuthProvider`; new modules add no logging (review-focus V-3) |
| I5 | Information disclosure | Admin data left in the in-memory query cache after sign-out on a shared browser | TanStack Query cache | Low / Low (was TM-2) | Clear the `admin` (or whole) query cache on sign-out, or scope keys by principal | **Yes (round 2)** — new `apps/studio/src/lib/auth/SessionCacheReset.tsx` rendered in `AppInner` calls `queryClient.clear()` when `useAuth().status === 'signedOut'`; no-op for `loading`/`signedIn`; listed in the file inventory with `sessionCache.test.tsx`; Data ownership and Security updated treating the cache as cleared on sign-out (TM-2 resolved) |
| I6 | Information disclosure | Authenticated admin responses cached and served to another user | CloudFront API behaviors | Low / High | `CACHING_DISABLED` on every API behavior; `ALL_VIEWER_EXCEPT_HOST_HEADER` forwards Authorization; new behavior inherits the same settings | **Yes** — design D8, Security; `web-hosting-stack.ts:212-224` |
| I7 | Information disclosure | Error text leaks policy internals or secrets | Error states / banners | Low / Low | TMF error shape (code/reason/message) from the platform; the probe never echoes provider errors or credentials; no stack traces rendered | **Yes** — design Error model, Security |
| I8 | Information disclosure | Non-JSON 200 (SPA fallback HTML on the un-forwarded hosted path) rendered as data or as an empty list | List/detail hooks | Medium / Low | `expectList` / `expectRecord` guards throw → retryable error state, never data or empty state | **Yes** — design Risks, Response guards, Error model |
| D1 | DoS | Unbounded audit/profile fetch (up to 5,000 rows) or polling overload | Audit/model-registry lists | Low / Medium | `limit=200` bounded newest-first page, server-side filters/paging, no polling, no `refetchInterval`, no live subscription, `retry: false` | **Yes** — design NFR Volumes, Service and query layer |
| D2 | DoS | Repeated connectivity tests drive provider cost/latency | `POST /modelProfile/{id}/test` | Low / Medium | Admin-only (Cedar `testModelProfile`), one bounded attempt, ≤ 10 s timeout, button disabled while in flight, API Gateway rate limits inherited | **Yes** — design Connectivity test, NFRs; `model-registry-stack.ts:170-176` |
| D3 | DoS | Retry storm amplifies a failing command | Command retries | Low / Medium | Manual Retry only; `retry: false` on queries and mutations; same key on retry converges to one change | **Yes** — design D5, Error model |
| E1 | Elevation | Non-admin mounts an admin screen and issues admin reads | Routes, queries | Medium / Low | `RoleGate` wraps the screen before any hook; zero requests on miss; API 403 fail-closed; 403 clears cached admin data | **Yes** — design D1/D2; `RoleGate.tsx` |
| E2 | Elevation | Role create/rename grants new privileges | `identity_role`, Cognito group, Cedar | Low / Medium | Membership is admin-only through Users and groups; role records grant no permit by themselves; role create cannot set `isSystem`; system-role name refused server-side; rename collisions refused (409) | **Yes (round 2)** — design Security, Risks; the `admin` system-role seed removes the screen-creation lockout (TM-1 resolved); non-admin platform role names recorded as residual r6 (§8) |
| E3 | Elevation | Non-admin hits a model-registry mutation or the connectivity test | model-registry API | Low / High | Cedar admin-only actions, fail closed; no side effect on 403 | **Yes** — design Security; `profiles.py`, `bindings.py` |
| E4 | Elevation | Revoked admin retains admin API access until a new token is issued | Access-token `cognito:groups` claim | Medium / Medium | Delivered platform property (role claim, ~60-min token); server Cedar is the enforcement; the design states the window; sign-in again applies the change | **Yes / accepted platform residual** — design D2, Risks, Security (see §8 R2) |
| E5 | Elevation | Agent bound to an inactive or missing profile leaves it unresolvable | Bind/rebind dialog, API | Low / Low | Choice lists active profiles only; server refuses a missing profile (400); a deactivated profile is not resolvable | **Yes** — design Model registry screen, spec delta (VS-2 resolved) |

## 5. Common checks

| Check | Result | Evidence / notes |
|---|---|---|
| **SSRF on any user-influenced URL** | Covered | The only user-influenced URL is the admin-set model profile `baseUrl`. Studio does not fetch it; the delivered probe resolves and validates it before any socket connect (blocks private, loopback, link-local incl. `169.254.169.254`, reserved, multicast, unspecified, and 6to4) — `domain.py:475-560,617-740`. The dev proxy target is allow-listed to `execute-api.us-east-2.amazonaws.com`, https, no userinfo/path/query/hash — `vite.proxy.ts:19-53`. Browser API base is bounded by CSP `connect-src 'self' <cognito>` — `web-hosting-stack.ts:181-195`. |
| **Callback spoofing and replay** | N/A | No inbound callback, webhook, listener or event consumer is added. Studio emits and consumes no events. |
| **IDOR and tenant isolation** | Covered (no new scoped access) | Admin resources (`role`, `auditEntry`, `modelProfile`, `agentModelBinding`, `registryAuditEntry`) are platform-wide by design and authorization-gated per request (Cedar). No customer-scoped route or resource is added; the Verified Permissions PM-to-customer scoping (ADR-0024/0051) is unchanged. `GET /auditEntry/{id}` and `GET /role/{id}` are admin-only (`readAudit` / `manageIdentity`). |
| **Injection — SQL** | Covered | Studio issues no SQL; inputs reach the server through the generated typed client as `params.query` / `params.path` / typed bodies (encoded); server SQL is parameterized (delivered, unchanged). |
| **Injection — command / OS** | Covered | No shell, no `child_process`, no `eval`/`exec` in the new modules; only `vite.config.ts` reads `process.env` at dev-server load. |
| **Injection — template / expression** | Covered | No template engine, no JSONata mapping, no expression evaluation of server or user text; React JSX escapes text children. |
| **Injection — prompt** | N/A | No agent, MCP tool, tool allowlist, or agent chat is added or changed. The screens edit configuration, not prompts. |
| **Secrets in logs, events or persisted state** | Covered (with TM-2 caveat) | No new log statement carries tokens, claims, secret references or response bodies; Studio never reads Secrets Manager; events are unchanged and carry no credential value; audit carries reference ids; browser state is in memory (sign-out cache clearing is TM-2). Secret references (identifiers) are rendered as text — not credential values. |
| **Mass assignment** | Covered | Role `PATCH`: server allowlist `{name (non-system), description}`, `isSystem` never applied (`roles.py:192-204`). Profile `PATCH`: `extra="forbid"`, `name`/`state` immutable (`profiles.py:96-120`, `domain.py:305`). Create payloads are closed (`extra="forbid"`). All admin-only. |
| **Unsafe deserialization** | Covered | JSON parsed by the generated client; `expectList`/`expectRecord` shape guards before use; no `eval`, no `JSON.parse` of untrusted code, no deserialization of arbitrary types. `runtime-config.js` is a deployment artifact, not user input. |
| **Replay safety of retried messages** | Covered | Command idempotency: one key per submission, reused on retry, principal-scoped server gate returns the original result and applies once (`galaxy_common/idempotency.py:155-158`); the connectivity test sends no key (read-only, spec-mandated). No queue or DLQ consumer is added. |
| **CSRF** | Covered | Bearer header from memory, no ambient cookie credential, no CORS, same-origin edge. |

## 6. Galaxy-specific checks

| Check | Result | Evidence / notes |
|---|---|---|
| **SSRF via registry URLs (allowlist; block private/link-local/metadata)** | Covered / N/A for the integration hub | The integration-hub system registry is out of scope (no connector/registry change). The model profile `baseUrl` is the only admin-supplied outbound URL on this change's path; the delivered probe's SSRF guard covers it (see §5). |
| **Callback spoofing (HMAC or OAuth, replay protection)** | N/A | No callback endpoint is added. |
| **IDOR — a PM sees only assigned customers, enforced by Verified Permissions** | Unchanged | No customer-scoped endpoint, query or cache is added; the PM scoping mechanism is untouched. Admin collections are admin-only. |
| **Prompt injection through tool outputs and documents, and agent tool overreach** | N/A | No agent, tool, MCP endpoint, eval or prompt changes. |
| **Secrets in durable step results, logs or events** | N/A / Covered | No durable function, step or callback is added. Logs and events carry no secret value (see §5). |
| **Mass assignment in TMF PATCH** | Covered | Role and profile `PATCH` allowlists/immutable fields verified above; the screens send only the documented fields. |
| **DLQ replay safety (idempotency)** | N/A for this change | No queue/DLQ path is added; admin command retries are idempotent (see §5). |
| **UI gate vs API enforcement** | Covered | `RoleGate` is an affordance; Cedar is the enforcement; a gate miss issues zero requests; a 403 clears cached data and applies no change. |
| **Model-registry admin UI over an API that allows authenticated reads** | Recorded residual (TM-3) | UI narrows to admin; the delivered `modelRegistryRead` permit is `permit(principal, action, resource)` (any authenticated principal; `identity-stack.ts:346-349`) and the model-registry spec requires authenticated reads. No credential value is exposed; baseUrl/provider/modelId/secret reference are internal configuration. Out of scope to change here (contract/spec/policy). |
| **Audit-entry reads** | Covered | `GET /auditEntry` and `/auditEntry/{id}` require Cedar `readAudit` (admin-only, `audit_entries.py:49,164-218`); `GET /registryAuditEntry` requires `readModelRegistryAudit` (admin-only, `audit.py:26-70`). Studio is read-only on both collections. |
| **Deferred `/tmf-api/modelRegistryManagement/*` forwarding** | Covered, with review-focus | One more additive behavior on the existing Studio distribution: same `CACHING_DISABLED`, `HTTPS_ONLY`, `ALL_VIEWER_EXCEPT_HOST_HEADER`, WAF; new behavior is not associated with the SPA routes function; Portal pick stays three; no new origin/CSP/resource/charge; runtime config carries `'/'` only. Verify at build (V-14). |
| **Dev proxy target configuration** | Covered, with residual | https-only, `execute-api.us-east-2.amazonaws.com`, no userinfo/path/query/hash, refuses to start on invalid value, raw value never echoed, non-`VITE_` env read with `process.env` in `vite.config.ts` only, dev-only (not in `build`), loopback bind. Residual: any API Gateway in us-east-2 matches the host pattern (see §8 R3). |
| **Browser state** | Covered | Tokens in memory; no `localStorage`; only PKCE verifier/state in `sessionStorage`; no new persistent storage (TM-2 on in-memory cache after sign-out). |
| **Least-privilege IAM / infra** | Covered | No new IAM role, user, policy, secret, origin, or resource; the deferred task adds only forwarding lines, a runtime-config value and a read-only stack property (`apiEndpoint`). `cdk-nag` expected clean; verify `npx cdk synth` at build if `infra/` changed. |
| **Dependencies** | Covered | No `package.json`/lockfile change; run `npm audit --omit=dev` for `apps/studio` and the root at review; `uvx pip-audit` unaffected by this change (no Python change) — record SKIP reason if not needed. |
| **XSS / untrusted HTML** | Covered | React text nodes only; no `dangerouslySetInnerHTML`; no `href` from server text. Verify at review (V-2). |

## 7. Findings

### TM-1 (major — RESOLVED round 2) — the `admin` role record created through the Role definitions screen is a non-system role and can be renamed, renaming the `admin` Cognito group and locking out every administrator

- **Owner:** `technical-designer` (design precondition and mitigation). A seed task, if added, is
  owned by `devops-engineer` at plan/build; a server-side hardening of `identity-access` is a
  separate later change for `solution-architect`.
- **Affected elements:** `identity_role` ↔ Cognito group ↔ Cedar `adminFullAccess`
  (`principal.roles.contains("admin")`); Role definitions screen (`/admin/roles`).
- **Evidence:**
  - `POST /role` creates the row with `is_system = false`: `RoleCreate` has only `name` and
    `description` (`services/identity-access/src/identity_access/roles.py:88-95,150-164`); the
    insert omits `is_system` (`roles.py:61`); the column default is `false`
    (`infra/lambda/migrations/src/galaxy_migrations/sql/0001_identity_role.sql:7`).
  - The dev seed creates no `admin` `identity_role` row (only `customerProjectManager` with
    `is_system=True`, `infra/lambda/seed/src/galaxy_seed/seed.py:272-280`; per-component seeds add
    `orderOperations`, `catalogManager`, `eventOperator`, `serviceDesigner`).
  - The design's precondition says the `admin` role record "is created from the Role definitions
    screen (the delivered `POST /role` get-or-creates the existing `admin` user-pool group) or by
    seed" (`design.md` Context › Seed reality (VS-6)).
  - The Role definitions screen offers name editing for any role with `isSystem === false`
    (`design.md` Detailed design › Role definitions screen), so an `admin` row created there is
    presented as "Not a system role" and its name is editable.
  - `PATCH /role/{id}` applies `name` whenever `not is_system` (`roles.py:202`) and renames the
    backing Cognito group: create the new group, move members, remove them from the old group,
    delete the old group (`roles.py:222-262`).
  - `adminFullAccess` requires `principal.roles.contains("admin")`
    (`infra/lib/identity-stack.ts:275-283`). Moving members out of the `admin` group removes the
    claim, so every admin-only operation is denied for every admin, and the same screen cannot be
    used to restore the name (no admin authority remains).
  - The delta spec's own scenarios assume `admin` is a system role: "Admin sees every role" GIVEN
    `admin` (system …); "A system role's description changes but its name is not editable" GIVEN
    role `admin` is a system role (`specs/studio/spec.md:91-113`). Creating the row via
    `POST /role` cannot produce `isSystem = true`, so the design's screen-creation path contradicts
    the spec as well as enabling the lockout.
  - The same class applies to any role record created through the screen whose name collides with
    a platform-seeded, Cedar-referenced Cognito group (e.g., `programManager`, `internalReadOnly`,
    `integrationEngineer`): the record is non-system and renamable, and renaming it renames the
    platform group.
- **Required mitigation:**
  1. Seed the `admin` `identity_role` row with `is_system = true` in the dev seed (an additive
     seed task, like the deferred hosting task, with its own write-scope grant for the seed asset;
     or extend the existing identity seed alongside `customerProjectManager`). The design must
     state that `admin` is a seeded system role and must **not** be created from the Role
     definitions screen; the same note applies to any platform role name.
  2. Record a follow-up `identity-access` hardening (refuse renaming a role whose name is a
     platform/Cedar role or whose backing Cognito group is platform-seeded, regardless of
     `is_system`) as a later change owned by `solution-architect`; this change cannot touch
     `services/**`.
  3. Keep the system-role name read-only in the UI and rely on the delivered server refusal for
     system roles; state the out-of-band recovery (restore the `admin` Cognito group) in the
     runbook.
- **Why this is a design gap:** the design already names the backing-group rename in its Risks
  section, but does not connect it to the non-system `admin` row its own precondition creates, nor
  to the lockout consequence, nor to the spec's `admin`-as-system-role scenarios.
- **Resolution (round 2, verified against the revised design and the delivered code):**
  - `design.md` Context › Seed reality now states the `admin` role is a **seeded system role**
    (`is_system = true`, canonical description), **never created from the Role definitions screen**,
    with the `POST /role` / default-`false` reason, the rename-lockout model and the same caution
    for platform/Cedar role names; the screen-creation precondition is removed everywhere
    (grep of the revised design shows only negative statements: "not created from the screen",
    "never creates it from the screen").
  - New Configuration › Seed task — `admin` system role: exact targets
    `infra/lambda/seed/src/galaxy_seed/seed.py` (get-or-create `admin` beside
    `customerProjectManager` with `is_system=True`; the delivered
    `store.get_or_create_role(name, description, is_system)` signature matches,
    `store.py:137-157`; insert-only, so the optional idempotent correction
    `UPDATE identity_role SET is_system = true, description = %s WHERE name = %s AND is_system = false`
    in `store.py` is specified, parameterized and scoped to `name = 'admin'`), and
    `infra/lambda/seed/tests/test_seed.py` assertions (is_system True, canonical description,
    one row on re-run, existing-row correction). No new Cognito group (the `admin` group is
    declared by Identity, `identity-stack.ts:178-183`), no user-role row, no resource, no IAM or
    secret; additive and idempotent.
  - Write-scope grant note and Task-level plan for `devops-engineer` (seed task can land with the
    app change and runs on dev before the demo; hosting task planned last), plus Migration Plan
    and Open Questions updates.
  - Role definitions screen note records platform roles are seeded, the system-role name stays
    read-only, the delivered server refusal is relied on, and the runbook records the out-of-band
    `admin` Cognito-group recovery.
  - Follow-up `identity-access` hardening (refuse renaming platform/Cedar role names or
    platform-seeded backing groups regardless of `is_system`) recorded in Risks/Trade-offs and
    Open Questions as a later change owned by `solution-architect`.
  - Data ownership, test criteria (SEED row, security precondition) and the traceability map are
    updated. Board thread `m-5496` reply `m-5510`; verified and closed by the raiser.
  - Remaining class (non-admin platform role names without a seeded `identity_role` row —
    `programManager`, `internalReadOnly`, `integrationEngineer`) is recorded as residual **r6**
    (§8) with the `solution-architect` follow-up as its owner.

### TM-2 (minor, advisory — RESOLVED round 2) — the in-memory query cache is not cleared on sign-out

- **Owner:** `technical-designer` (design correction or add the clearing to the file inventory and
  tests); implemented by `frontend-developer`.
- **Evidence:** `design.md` Data ownership says the query cache is "cleared on sign-out". The
  delivered `signOut` calls `clearSession()` only, which clears tokens, user and the refresh timer
  (`apps/studio/src/lib/auth/AuthProvider.tsx:74-86,170-173`); the `QueryClient` is created once in
  `AppProviders` (`apps/studio/src/App.tsx:18-26`); no file in the file inventory clears it.
- **Threat:** on a shared browser/tab, an admin signs out and the next caller signs in without a
  reload; the previous admin's cached roles, profiles (incl. secret references and base URLs),
  bindings and audit rows stay in the JS heap until reload. The `RoleGate` still prevents a
  non-admin from rendering the admin screens, and the cache is memory-only, so impact is low.
- **Mitigation:** clear the `admin` (or whole) query cache when auth status becomes `signedOut`
  (or scope admin query keys by the caller's `sub`); add the change and a test to the file
  inventory. Either implement it or correct the Data ownership claim.
- **Resolution (round 2, verified):** `design.md` now adds `SessionCacheReset`
  (Integration › Sign-out cache reset, UI › File inventory, Data ownership, Security, test
  criteria). Verified against the delivered code: `AuthContext` is exported
  (`AuthProvider.tsx:57`) and `AuthStatus` includes `signedOut` (`AuthProvider.tsx:43`), so the
  component and its test are implementable; `AppInner` sits below both `AuthProvider` and
  `QueryClientProvider` (`App.tsx:18-33`), so `useAuth()` and `useQueryClient()` are available;
  installed `@tanstack/query-core` 5.108.9 exposes `QueryClient.clear()`, and a runtime check
  confirms it empties both the query and mutation caches (`queryClient.clear()` calls
  `#queryCache.clear()` + `#mutationCache.clear()`); `useQueryClient` is exported from
  `@tanstack/react-query`. The component is a no-op for `loading`/`signedIn`, and it clears both
  the new `admin` prefix and the delivered `identity` prefix on sign-out or a failed refresh. The
  file inventory lists the `App.tsx` edit, `SessionCacheReset.tsx` and `sessionCache.test.tsx`.
  Board thread `m-5495` reply `m-5511`; verified and closed by the raiser.

### TM-3 (minor, advisory — accepted residual, unchanged round 2) — non-admin authenticated reads of model-registry profiles and bindings

- **Owner:** `solution-architect` (follow-up decision/change); recorded for this change.
- **Evidence:** the delivered `readModelRegistry` permit is
  `permit(principal, action == GalaxyIdentity::Action::"readModelRegistry", resource);`
  (`infra/lib/identity-stack.ts:346-349`), applying to Users and Clients; the model-registry spec
  requires reads and resolution "available to authenticated callers"; the design's D3 narrows only
  the Studio UI and records the residual (design Risks and Security).
- **Risk:** any signed-in caller (or M2M token) can read provider, base URL, model id, auth type,
  secret reference (a pointer, not a value), timeout, max tokens, fallback, state and agent
  bindings. No credential value is exposed; the data is internal configuration.
- **Disposition:** accepted for this change (changing the policy or spec is out of scope; the
  model-registry contract and services are not modified here). The threat model records it for a
  later decision: either keep authenticated reads by spec, or narrow `readModelRegistry` to admin
  in a separate change.

## 8. Residual risk register (accepted, with owner)

| ID | Residual | Owner | Why accepted / note |
|---|---|---|---|
| R1 | Non-admin authenticated reads of model-registry configuration (profiles, bindings) | `solution-architect` | Spec-mandated authenticated reads; UI-only narrowing; no credential values (TM-3). |
| R2 | Revoking the `admin` Cognito group takes effect only with a new access token (up to the access-token lifetime) | `solution-architect` | Delivered platform property (role claim, ADR-0024/0051); Cedar remains the enforcement; the design states the window and the runbook says "sign in again". Out of scope. |
| R3 | Dev proxy host guard accepts any `execute-api.us-east-2.amazonaws.com` subdomain (a developer could point it at a non-Galaxy API Gateway in the region and send their dev bearer token there) | `technical-designer` (note) | Dev-only, loopback-bound, explicit env var, not in the bundle; inherits the delivered event-hub guard pattern. Keep the event-hub wording "use the dev API endpoint" in the README/runbook. |
| R4 | Dev seed preconditions (no `admin` role row, no profiles/bindings) | `delivery-planner` (runbook/demo) + `devops-engineer` (seed task) | **Resolved in design (round 2):** the `admin` `identity_role` row is seeded with `is_system = true` by the additive dev-seed task (Configuration › Seed task — `admin` system role; write scope `infra/lambda/seed/**`, run on dev before the demo); never created from the screen; the demo/runbook keep the profiles/bindings precondition and the out-of-band `admin` Cognito-group recovery. |
| R5 | Direct API calls bypass CloudFront/WAF (ADR-0048 consequence) | — (accepted platform property) | The APIs enforce JWT + Cedar themselves; WAF is defense-in-depth for the browser edge only. |
| R6 | Platform/Cedar role names without a seeded `identity_role` row (`programManager`, `internalReadOnly`, `integrationEngineer`) are still exposed to the same rename class as TM-1: an admin could create a non-system role record with such a name and rename it, renaming the platform Cognito group and dropping that role's authority | `solution-architect` (follow-up change) | Admin-only, deliberate action; the design records the caution (never create platform/Cedar role names from the screen) and the follow-up `identity-access` hardening (refuse renaming platform/Cedar role names or platform-seeded backing groups regardless of `is_system`) as a later change owned by `solution-architect`; this change cannot touch `services/**`. Recorded, not blocking. |

## 9. Review-focus items for the security review (`stage: review-security`)

Carry these into the code review of the implementation; each is a verification to run against the
actual diff, not a claim.

1. **Gate isolation (V-1):** `RoleGate` wraps each of the three screens before any query hook runs;
   a gate miss renders `AccessRefused` and issues **zero** requests (assert via the tests); the
   gated child never mounts.
2. **Untrusted text (V-2):** grep the new `apps/studio/src/features/**` and
   `components/**` files for `dangerouslySetInnerHTML`, `dangerously`, `href={`, `src={`,
   `window.open`, `eval(`, `new Function`, `innerHTML`; confirm every server-returned string is a
   React text child and no URL/href is built from a response; confirm `baseUrl` is text, not a link.
3. **Browser storage and logging (V-3):** grep the new files and `clients.tsx`/`App.tsx` for
   `localStorage`, `sessionStorage`, `console.log`, `cookie`, `document.cookie`; confirm no log
   carries tokens, claims, `Authorization`, `Idempotency-Key`, secret references or response
   bodies. Confirm tokens stay in memory.
4. **No credential surface (V-4):** grep for `type="password"`, `credential`, `secretValue`,
   `apiKey` field ids/labels, `secret-value`, `token` inputs; confirm the only secret field is a
   plain-text `secretReference` input with `autoComplete="off"` and help text, and that the table,
   form and audit views render the reference only. Confirm the connectivity result region renders
   status/reason/time only.
5. **Idempotency headers (V-5):** confirm `Idempotency-Key` is set via `params.header` (or merged
   headers) on all eight command operations and is **absent** on `POST /modelProfile/{id}/test`;
   confirm the per-submission lifecycle (same key on retry, new key on edit, cleared on success and
   on 400/409, kept on 503/network), that keys are never persisted or logged, and that
   `application/merge-patch+json` is set on the three PATCH operations.
6. **Error mapping and cache clearing (V-6):** confirm 403 → screen `AccessRefused` with the
   server `reason` and `correlationId`, `removeQueries` on the `admin` prefix only (does not clear
   the delivered `identity` prefix), and no change applied; 503 → `ErrorState` with correlation id
   and retry; network/non-JSON → `ErrorState` with `correlationId=null`; no hard-coded server
   refusal text; `expectList`/`expectRecord` applied to every list/detail hook and never an empty
   state in place of an error.
7. **Client wiring (V-7):** `MODEL_REGISTRY_TMF_BASE = '/tmf-api/modelRegistryManagement/v1'`;
   base URL from `VITE_MODEL_REGISTRY_API_BASE_URL` with `window.__GALAXY_CONFIG__` override and
   empty/`/` = same-origin; `authFetch` preserves `Idempotency-Key` and merge-patch
   `Content-Type`, adds `Authorization` and `X-Correlation-Id`; no hard-coded host in the bundle.
8. **Dev proxy (V-8):** `resolveModelRegistryProxyTarget` (or the shared `resolveGuardedProxyTarget`)
   rejects `http:`, non-`execute-api.us-east-2` hosts, lookalike suffixes, userinfo, path/query/hash
   and malformed input; unset/blank → null; invalid → throws at config load; the env var is
   non-`VITE_`, read with `process.env` in `vite.config.ts`, and does not appear under
   `apps/studio/src`; `server.proxy` entry has `target`, `changeOrigin: true`, `secure: true` and
   no `rewrite`/`configure`; `build` has no proxy; no header logging; error messages do not echo
   the raw target.
9. **Query lifecycle (V-9):** admin list queries use `staleTime: 0` and `refetchOnMount: 'always'`;
   no `refetchInterval`, no `refetchOnWindowFocus` / live subscription; mutation invalidation in
   `onSettled`; verify the sign-out cache reset (V-18).
10. **Role form (V-10):** system role name is read-only with no input; `isSystem`/`id`/`href` are
    never in the request body; minimal diff; empty diff closes with no request; blank-name rule is
    the only client rule and submits no request; non-system rename sends `name` (and `description`
    when changed) in one PATCH.
11. **Profile form and binding (V-11):** `name` and `state` never in the create/edit body; fallback
    picker excludes the edited profile and offers "No fallback"; clearing fallback sends `null` on
    update and omits it on create; bind/rebind choice lists only active profiles; no active
    profile → save disabled, no request; exactly one binding-change request per save; closing
    without saving sends nothing.
12. **Audit screen (V-12):** filter values are sent via `params.query` (no manual URL string
    concatenation) and trimmed; UTC conversion via `new Date(value).toISOString()` with invalid
    empty values omitted; detail read is enabled only while a dialog has an id; 404 renders
    not-found; one list's error keeps the other list's rows and retries alone.
13. **No new client-side enforcement substitute (V-13):** confirm the screens make no assumption
    that the UI gate prevents server access; a `403` path exists for every read and command; and
    no denial/refusal is rendered without the server's reason + correlation id where the platform
    supplies one.
14. **Deferred infra task (V-14, when `infra/` changes land):** read the diff for
    `infra/lib/web-hosting-stack.ts` (`PREFIX` entry exactly `/tmf-api/modelRegistryManagement/*`,
    Studio `apis` pick adds only `modelRegistry`, Portal pick unchanged at three,
    `VITE_MODEL_REGISTRY_API_BASE_URL: '/'`), `infra/bin/galaxy.ts`
    (`modelRegistry: modelRegistry.apiEndpoint`), `infra/lib/model-registry-stack.ts` (only the
    `apiEndpoint` property, no resource change) and `infra/test/web-hosting-stack.test.ts`. Confirm
    the new behavior inherits `CACHING_DISABLED`, `HTTPS_ONLY`,
    `ALL_VIEWER_EXCEPT_HOST_HEADER`, the web ACL and no route-rewrite function; no new origin, CSP
    entry, IAM, secret or resource; run `npx cdk synth` (or the infra test) and read `cdk-nag`
    output — no new suppression expected.
15. **Scans (V-15):** `npm audit --omit=dev` for `apps/studio` and the root; report high/critical
    findings. `uvx pip-audit` only if a Python lockfile changed (this change adds none; record the
    SKIP reason). Check that no `package.json`/lockfile was modified.
16. **Tests (V-16):** confirm the security suite covers non-admin 403 on every admin read/command
    and the connectivity test (no change, no data), zero requests on the gate, no credential in
    any response/audit/rendered text, no credential input control, the dev-proxy guard rejections
    and build absence, tokens not in storage/logs, no new CSP origin, no new IAM/secret; confirm
    the seeded `admin` role is a system role precondition and the seed test asserts it (V-17).
17. **Seed task (V-17, when `infra/lambda/seed/**` changes land):** read the diff for
    `seed.py`, `store.py` and `test_seed.py`. Confirm `admin` is written with `is_system = True` and
    the canonical description; the call matches the delivered
    `get_or_create_role(name, description, is_system)` signature; no new Cognito group, user or
    `identity_user_role` row is created; no new resource or IAM; the existing-row correction (if
    taken) is a single parameterized statement scoped to `name = 'admin' AND is_system = false`
    (`UPDATE identity_role SET is_system = true, description = %s WHERE name = %s ...`), not
    string-built SQL; the seed remains idempotent (one row on re-run); the test asserts
    `is_system = True`, description, idempotency and (if taken) the correction, with the delivered
    `customerProjectManager` assertion still green; confirm the seed has been run on dev and the
    Role definitions screen lists `admin` as `System role` with its name read-only. Run the seed
    tests (`uv run --directory infra/lambda/seed pytest tests -q` or the repo's seed test command)
    and record the result.
18. **Sign-out cache reset (V-18):** `apps/studio/src/lib/auth/SessionCacheReset.tsx` is rendered
    inside `AppInner` (below `AuthProvider` and `QueryClientProvider`), calls
    `queryClient.clear()` in an effect only when `useAuth().status === 'signedOut'`, and is a
    no-op for `loading`/`signedIn`; it touches no storage; the dependency array is
    `[status, queryClient]`; the file is imported in `App.tsx` and listed in the inventory; the
    component test (`sessionCache.test.tsx`) seeds an `admin` query and an `identity` key, flips
    status to `signedOut`, asserts the query and mutation caches are empty and the admin data is
    gone, and asserts a `signedIn`/`loading` render leaves the cache untouched. Confirm no other
    component or effect clears the cache on every navigation, and that a normal silent refresh
    (status stays `signedIn`) does not clear it.

## 10. Round 2 re-review — verification of the TM-1 and TM-2 fixes

Round 1 returned `CHANGES_REQUESTED` (TM-1 major; TM-2, TM-3 advisory). Technical-designer replied
on board threads `m-5496` (reply `m-5510`) and `m-5495` (reply `m-5511`) and revised `design.md`;
no code, contract or shared-package change was made by the design fix. The fixes were checked
against the revised `design.md` and the delivered code, not the replies alone:

- **TM-1 resolved.** Revised `design.md` is consistent and the passed checks are recorded: the
  `admin` role is a seeded system role (`is_system = true`, canonical description) and is never
  created from the Role definitions screen (Context › Seed reality; Role definitions screen note);
  the screen-creation precondition is removed everywhere (only negative statements remain); the
  seed task has exact targets (`seed.py`, optional `store.py` correction, `test_seed.py`), its
  write-scope grant, a task-level plan for `devops-engineer`, Migration Plan/Open Questions and a
  test assertion; the `store.get_or_create_role(name, description, is_system)` signature and the
  insert-only behavior were verified (`store.py:137-157`); the `admin` Cognito group is declared by
  the Identity stack (`identity-stack.ts:178-183`); the optional correction is a single parameterized
  `UPDATE` scoped to `name = 'admin' AND is_system = false`; no new group, user, user-role row,
  resource, IAM or secret; the follow-up `identity-access` hardening is recorded for
  `solution-architect`; the runbook/demo record the out-of-band `admin` Cognito-group recovery;
  Data ownership, test criteria and the traceability map (SEED row) were updated. The remaining
  platform-role-name class is recorded as residual r6 with its owner.
- **TM-2 resolved.** Revised `design.md` adds `SessionCacheReset` (Integration › Sign-out cache
  reset; file inventory; Data ownership; Security; test criteria). Verified implementable and
  effective against the delivered code: `AuthContext` and `AuthStatus` (`signedOut`) are exported
  (`AuthProvider.tsx:43,57`); `AppInner` is below `AuthProvider` and `QueryClientProvider`
  (`App.tsx:18-33`); `@tanstack/query-core` 5.108.9 provides `QueryClient.clear()`, confirmed at
  runtime to empty the query and mutation caches; `useQueryClient` is exported from
  `@tanstack/react-query`; the component is a no-op for `loading`/`signedIn` and clears both the
  `admin` and `identity` prefixes on sign-out or failed refresh; the component test plan covers the
  cache-empty and no-op cases.
- **TM-3 unchanged.** Still an accepted residual with owner `solution-architect` (§7 TM-3, §8 R1),
  recorded in the revised design Risks/Trade-offs.
- **No new major threat.** The two changes add no new server surface, origin, cache, CSP entry,
  IAM, secret or dependency; the seed change is additive/idempotent and scoped to the `admin` role
  row (T9), and `SessionCacheReset` only deletes in-memory cache entries (I5). The prior
  trust-boundary, secret-reference, idempotency, audit and dev-proxy mitigations remain in the
  revised design (spot-checked: UI gate vs API enforcement, secret references only, dev proxy
  guard, CSP and origins, tokens and claims, XSS/untrusted text, deferred hosting task).
- **Documentation note (not a security finding):** `proposal.md` was not updated with the additive
  dev-seed task (`infra/lambda/seed/**`) now described in `design.md` and its task-level plan; the
  planner should take the write scope from `design.md`. Recorded as an advisory nit for
  `product-analyst`.

## 11. Verdict

**PASS (round 2).** TM-1 and TM-2 are verified resolved in the revised `design.md` against the
delivered code; TM-3 remains an accepted residual with an owner (`solution-architect`); residual
r6 (platform role names without a seeded row) is recorded with the `solution-architect` follow-up
change as its owner; no new major or blocking threat appears. The trust-boundary design itself
remains sound: the UI gate is an affordance with Cedar fail-closed enforcement, secret references
are the only secret surface and no credential value or input exists, idempotency keys are per
submission and principal-scoped, audit reads are admin-only and append-only, the dev proxy guard
is fail-fast and dev-only, the dev-seed change is additive and idempotent, sign-out clears the
query cache, and the deferred forwarding lines add no origin, cache, CSP, IAM or resource. The
findings are carried to `stage: review-security` as review-focus items V-1..V-18.

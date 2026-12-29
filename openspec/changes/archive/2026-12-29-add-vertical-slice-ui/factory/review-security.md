# Security review — add-vertical-slice-ui

- **Verdict:** **PASS** (0 blocker, 0 major; 1 minor advisory + 1 nit advisory; minors/nits do not block PASS)
- **Round:** re-review after the code-review F-1 fix (`/factory` run `93a4642e-f159-4171-9cee-6d2a195b7440`, attempt 1). Supersedes the prior security round on run `c08a4395-3fe5-4e3c-ad12-fe3d7972a304`.
- **Stage / attempt:** review-security · 1
- **Baseline:** `AGENTS.md` §2.4, §7, §8.5, §8.6, §8.8; ADR-0034; threat model `factory/threat-model.md`; design HLD "Security" (lines 449–469) and Detailed design "Security and IAM" (lines 797–817) + LLD-D1/D3/D5/D6/D7/D8; modes: code.
- **Implementation digest (`evidence digest add-vertical-slice-ui`):** `de38c716de2803b901600c78da73e77fe1a1ad42c874508eca98c66fc5f78c7a` — obtained **before** this review and re-checked **after** (identical).
- **Test run (assigned):** `0db9d821-688d-4c0f-b9e1-72db555e2daa:1`
- **Validation run (reference):** `68c09475-fa19-4ee1-aa1f-abea750a6e30:1`
- **Checkout:** `change/add-vertical-slice-ui`, base `a56c4409`, uncommitted slice in working tree; only this report written this round.
- **Board:** no open threads addressed to security-reviewer (`board threads --open --to security-reviewer --run 93a4642e-…` → none); prior advisory threads `m-3765` (SEC-1) and `m-3766` (SEC-2) remain open, non-actionable. No new board posts this round (no new findings).

## Scope reviewed

Full change against base `a56c4409`, plus the F-1 delta.

- **F-1 delta (only files changed since the prior security PASS):** `apps/studio/src/features/order-operations/FalloutQueue.tsx`, `apps/studio/src/features/order-operations/FalloutQueueScreen.tsx`, `apps/studio/src/test/falloutQueueScreen.test.tsx`.
- **Full change re-confirmed unchanged elsewhere:** `packages/ui-kit/src/{live/*,PlanGraph.tsx,AccessRefused.tsx,StatusBadge.tsx,index.ts,__tests__/*}`, `apps/studio/src/{App.tsx,router.tsx,routes/RootLayout.tsx,components/RoleGate.tsx,lib/{roles.ts,auth/config.ts,api/clients.tsx,events/*},features/order-operations/*,test/*}`, `apps/project-portal/src/{router.tsx,components/LiveStatus.tsx,hooks/queries.ts,lib/events/*,routes/{ProjectStatusView.tsx,ProjectDetailView.tsx},lib/auth/config.ts,test/*}`, `tests/security/test_vertical_slice_ui_security.py`, `tests/e2e/{studio-order-operations,portal-project-status}.spec.ts`, `docs/{adr/0034-live-channel-interface-and-authorization.md,demo/add-vertical-slice-ui.md}`, app READMEs. Inputs read this round: `factory/threat-model.md`, `design.md` (HLD + LLD Security/IAM), refreshed `factory/test-report.md`, prior `factory/review-security.md`, `factory/review-code.md` F-1..F-9, generated clients, `openapi-fetch` path serializer, TanStack Router param decoding.

Protected paths (`contracts/`, `services/`, `infra/`, `packages/api-clients/src/generated/`) have **no** working-tree change (`git status --porcelain -- <paths>` empty — re-checked this round).

## F-1 fix — security assessment

F-1 (code-review major, correctness/UX) lifted the fallout action banner state and command out of `FalloutQueue` into exported `useFalloutActions()` + `FalloutActionBanner`, added an optional controlled `actions` prop, made `FalloutQueueScreen` own the state and render the banner above the state content, and added two screen-level regression tests (409 and 200 on the last open task → refresh empties the queue → banner stays alongside `fallout-empty`).

**Security conclusion: no weakening — the fix is security-neutral.** Verified in the changed code:

- **AuthN/AuthZ unchanged.** `FalloutQueueScreen` keeps `RoleGate` around `FalloutQueueScreenContent`; a role miss still mounts nothing (zero reads, zero subscription) — asserted by the unchanged `studio__fallout_queue_screen__role_gate` tests. The command still goes through `useActOnFalloutTask` → generated `POST /falloutTask/{id}/actions` with the same Cedar-enforced endpoint; no new request path or operation.
- **Input handling / mass assignment unchanged (T2).** `runAction` still sends `{ action }` only (`FalloutActionName` union `retry|skip|compensate`) with the dialog's `Idempotency-Key`; the F-1 regression tests assert `body === { action: 'retry' }`, `pathParams === { id: 'ft-2' }`, and a UUID `Idempotency-Key` header on the POST. No PATCH; body is not widened.
- **PONR fail-closed unchanged (T3).** Compensate still renders only when `job?.pastPONR === false` (`FalloutQueue.tsx:332`); hidden when the job is unknown or `pastPONR !== false`. The order-scoped panel on `OrderDetailScreen` still renders `FalloutQueue` without `actions` (standalone inline banner), so its behavior is unchanged.
- **Idempotency/replay unchanged (T5, R2).** `FalloutActionTrigger` key lifecycle is untouched: one `Idempotency-Key` per dialog instance, re-used on resubmission, rotated after the confirmation settles (`FalloutQueue.tsx:245-255`). The controlled prop does not alter key handling; the screen's `useFalloutActions` is the single command runner (the inner `FalloutQueue` still calls `useFalloutActions()` unconditionally for hook-order safety, but only the controlled `actions` object is invoked in the screen — one POST, verified by the tests' single-POST assertions). F-5 (a dismissed confirmation reuses an unused key for the next confirmation) remains non-security-relevant: no POST was ever sent with that key, so there is no replay or double-apply risk.
- **Information disclosure unchanged (I4).** `FalloutActionBanner` renders `reason`, `message`, `correlationId` as React text nodes exactly as the prior inline banner did — no `dangerouslySetInnerHTML` (grep confirms only the comment mentions it), no server text interpreted as HTML. On a 403 `AccessRefused` still renders and the controls/rows are absent.
- **No new storage, logging, API-key or secret material.** Grep over the three changed files for `dangerouslySetInnerHTML`, `localStorage`/`sessionStorage`, `console.`, `api[_-]?key`, `VITE_APPSYNC*KEY*`, `eval(`, `new Function(` → only two doc comments mention `dangerouslySetInnerHTML`; no matches for the rest. No token or credential is read, stored, logged or moved by the refactor.
- **Authz/access surface unchanged (S1, S2, E1).** Nothing in the delta touches clients, token handling, routing, roles or the live channel.

Code-review findings F-3..F-9 (advisory, carried) assessed for security impact: **F-8** (`RootLayout` `try/catch` around the live-context probe) is not an auth control — the API/Cedar remains the enforcement; **F-9** (provider-wide dedupe on event id before path context, provisioning contract) can only *suppress* an invalidation (liveness degradation, never displays unauthorized data; the ≤ 30 s poll converges) — correctly owned by `technical-designer` and pinned for the provisioning change; **F-3/F-4/F-6/F-7** have no security dimension (F-4 overlaps the carried SEC-1 advisory). None is a security defect or a blocker.

## Checks performed in this assignment (fresh evidence)

| Check | Command / inspection | Result |
|---|---|---|
| Implementation digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-vertical-slice-ui` | PASS — `de38c716de2803b901600c78da73e77fe1a1ad42c874508eca98c66fc5f78c7a` |
| Implementation digest after review | same, after writing this report | PASS — same digest `de38c716de2803b901600c78da73e77fe1a1ad42c874508eca98c66fc5f78c7a` |
| Security assertion suite | `uv run pytest tests/security/test_vertical_slice_ui_security.py -q` | PASS — 9 passed |
| ui-kit tests (live module, PlanGraph, AccessRefused, StatusBadge, a11y) | `npm run test -w @galaxy/ui-kit` | PASS — 13 files, 122 passed, 0 failed |
| Studio tests (incl. F-1 regression tests, `orderOperationsSecurity`, `studioLiveInvalidation`, orders/detail/fallout/live) | `npm run test -w apps/studio` | PASS — 12 files, **258 passed** (was 256; +2 F-1 regression tests), 0 failed |
| Portal tests (incl. `liveEvents`, `liveInvalidation`, `portalQueries`, `projectStatus*`) | `npm run test -w apps/project-portal` | PASS — 15 files, 167 passed, 0 failed |
| Dependency audit — ui-kit | `npm audit --omit=dev --workspace @galaxy/ui-kit` | PASS — 0 vulnerabilities |
| Dependency audit — studio | `npm audit --omit=dev --workspace @galaxy/studio` | PASS — 0 vulnerabilities |
| Dependency audit — portal | `npm audit --omit=dev --workspace @galaxy/project-portal` | PASS — 0 vulnerabilities |
| Python dependency audit | `uvx pip-audit` per lockfile | SKIP — no Python file changed (`services/**`, `packages/py-common/**`, `agents/**`, `simulators/**` untouched) |
| Protected-path scope | `git status --porcelain -- contracts services infra packages/api-clients/src/generated` | PASS — empty |
| F-1 changed-file grep: unsafe HTML / storage / logging / API-key / eval over `FalloutQueue.tsx`, `FalloutQueueScreen.tsx`, `falloutQueueScreen.test.tsx` | `grep -nE "dangerouslySetInnerHTML\|localStorage\|sessionStorage\|console\.\|api[_-]?key\|VITE_APPSYNC[A-Z_]*KEY\|eval(\|new Function("` | PASS — only two doc-comment mentions of `dangerouslySetInnerHTML`; no other matches |
| Guarded-view no-unsafe-HTML + no-API-key + token-storage source walk (three roots) | covered by `tests/security/test_vertical_slice_ui_security.py` (9 passed) and Studio `orderOperationsSecurity.test.tsx` (in the 258) | PASS |
| Fallout action body/header/idempotency and PONR fail-closed | test assertions in the 258 (incl. new F-1 tests) + source inspection (`FalloutQueue.tsx:245-255,332`, `queries.ts:303-309`) | PASS |
| `FalloutQueue` call sites after F-1 | `grep -rn "FalloutQueue\|useFalloutActions\|FalloutActionBanner" apps/studio/src` | PASS — screen = controlled banner; order detail = standalone inline banner (unchanged) |

## Threat-model mitigations — re-confirmed over the full change

Every in-scope mitigation from `factory/threat-model.md` §3 is implemented and remains so after F-1. Evidence is the delivered code plus the fresh suites above (the full change is identical to the prior PASS round except the F-1 delta assessed above).

| ID | Mitigation | Verified? | Evidence (post-F-1) |
|---|---|---|---|
| S1 | AuthN on every REST read/command (handler-side) | Yes | No backend/contract change; Studio `clients.tsx:66-88` and Portal `clients.tsx:42-59` attach `Authorization: Bearer <in-memory token>` to every request on the fixed base; only projection reads + one `POST` used |
| S2 | UI role gate convenience only; API Cedar 403 is enforcement | Yes | `RoleGate` wraps screens (`OrdersScreen`, `OrderDetailScreen`, `FalloutQueueScreen`); zero-read/no-subscription on miss asserted (`studio__order_ops_gate__role_refused_no_reads`, `studio__fallout_queue_screen__role_gate`) |
| S3 | Per-subscriber channel authorization (pinned, deferred) | Yes (pinned, deferred) | No AppSync Event API/authorizer in this change (no endpoint → no socket); client builds only validated channel paths (`channels.ts`); authorizer contract pinned design L640 / threat-model §7 |
| S4 | No API key in frontend; JWT only; no socket without token | Yes | `transport.ts:36-43` rejects non-`wss://`, `:320-323` throws when `getAccessToken()` is null; source-walk tests pass; no `VITE_APPSYNC*KEY*`/API-key assignment in the three roots |
| S5 | Forged event cannot write displayed state | Yes | Studio `invalidation.ts` invalidates only (`setQueryData` not called, test); Portal `patchEventCache` has no case for the new product-ordering/milestone events; `deliver()` dedupes |
| S6 | Captured JWT replay bounded by delivered verification | Yes | No token-verification code changed; access token only as `Authorization` to fixed API base and in the `wss://` subprotocol/subscribe `authorization` object |
| T1 | Order-id/channel-segment validation; invalid → no request/subscription | Yes (+ minor SEC-1) | `OrdersScreen.tsx:28,64-70` `^[A-Za-z0-9_-]{1,128}$` + inline error, 14 hostile cases rejected with zero requests; `invalidation.ts:35` same regex; `channels.ts:13` strict segment pattern → `null` → no subscribe frame. Route param not re-validated → SEC-1 advisory (unchanged, non-blocking) |
| T2 | Mass assignment on fallout action | Yes | POST body `{ action }` only (`queries.ts`, `FalloutQueue.tsx:320,330,341`); F-1 regression tests assert `body == { action: 'retry' }` + `Idempotency-Key`; no PATCH |
| T3 | PONR affordance fail-closed; server enforces | Yes | `FalloutQueue.tsx:332` renders Compensate only when `job?.pastPONR === false`; tests `compensate_offered_pre_ponr_only` (unit + screen). Server enforcement unchanged |
| T4 | Events cannot poison cache | Yes | Studio: no `setQueryData`; Portal: new events use only `str(ctx.projectId)`; user-channel events map to no project keys (tests) |
| T5 | Redelivery/dedupe; idempotent action | Yes | `SeenEventIds` FIFO 500; `deliver()` dedupes on `event.id`; per-dialog `Idempotency-Key` re-used on resubmit, rotated on settle (`FalloutQueue.tsx:245-255`); tests `same_key_resubmitted_once`/`new_confirmation_new_key`; 30 s poll idempotent |
| T6 | Another order/project event touches no open-view key | Yes | Studio map keys from validated identifiers, never a bare `['orderPlan']`/`['orderStatus']`; Portal scoped by subscription `ctx.projectId`; `projectIdFromPaths` accepts only an exact `/projects/{valid segment}`. `['orderPlans']` prefix collateral re-read → SEC-2 nit (no exposure) |
| R1 | Audit of fallout actions server-side | Yes | No UI audit write added; UI sends `{ action }` + key only; server audit unchanged |
| R2 | Same key returns original result, no double audit | Yes | `Idempotency-Key` required on the command; client sends one per dialog; same-key resubmission test |
| I1 | IDOR — PM sees only assigned customers | Yes | Portal view adds no client-side customer filter; sites/milestones `enabled` on `project.isSuccess` only (`ProjectStatusView.tsx:306-307`, `queries.ts:195,219`) → unassigned 403 triggers zero downstream reads (tests); server row-scoping unchanged; 403 renders `AccessRefused`, no data |
| I2 | Cross-customer leak via `/projects/{projectId}` | Yes | `projectChannel` validated segment; `ctx.projectId` only from exact project path; other-project event test passes |
| I3 | Studio channels equal REST read authorization | Yes (accepted) | Deferred authorizer pinned to Cedar `viewOrchestrationData` (same as REST read); no endpoint provisioned |
| I4 | Refusal/error states disclose no data | Yes | `AccessRefused`/`ErrorState`/`FalloutActionBanner` render TMF `reason`/`message` + correlation id only as text nodes; 403 precedence renders no rows/panel data (tests incl. new F-1 banner tests) |
| I5 | Token/secret not leaked via storage, logs, URL, error text | Yes | Token only in subprotocol/`authorization` (`wss://`), never URL; in-memory and nulled on `disconnect`; no `console.*` in live/event modules (grep + tests); no localStorage; sessionStorage PKCE only |
| I6 | No secret/PII in events/projections/step results | Yes | No durable step in this change; UI renders only projection fields; no secret introduced; docs reference secret names only |
| I7 | Browser does not exfiltrate JWT to attacker host | Yes | Endpoint is build-time `VITE_APPSYNC_EVENTS_URL`; `wss://` only; channel paths from validated segments; no URL from event/projection/user data |
| D1 | Poll/refresh storm bounded | Yes | `FALLBACK_POLL_MS = 30_000` defined once (`cache.ts`) and used by all hooks (asserted); `limit` 100; reconnect `min(1000*2^n, 30000)` + ±20 % jitter; seen-id FIFO 500; single-flight connect |
| D2 | Long-lived connection / many subscriptions | Partially — accepted | Deferred authorizer per-channel; client reconnects bounded; no endpoint provisioned here; residual accepted |
| E1 | Client-side role manipulation does not elevate access | Yes | `RoleGate` miss zero reads/subscriptions (tests); API 403 renders `AccessRefused` with no data |
| E2 | `integrationEngineer` screen/channel scope | Yes (accepted) | Screen gate `orderOperations`/`admin` (`roles.ts:39`); API/channel authorization equals read authorization |
| E3 | Deferred authorizer/bridge least privilege | Yes (pinned, deferred) | No IAM/infra in this change (`infra/**` untouched); pinned design L640–641 / threat-model §7 for provisioning |
| ADV-1 | Loose order-id regex allowing dots | Resolved (prior round) | Design L814 and `OrdersScreen.tsx` use `^[A-Za-z0-9_-]{1,128}$`; Python security test asserts it and rejects `.`/`..`/leading-trailing dots |
| ADV-3 | Loose channel segment regex | Resolved (prior round) | `channels.ts` `SEGMENT_PATTERN` is the AWS strict pattern; test asserts the loose `1,50` pattern is gone |
| ADV-2 | Bridge channel validation / `listMilestone` orderId filter row-scoping / authorizer `cognito:groups` | Deferred | Confirmed absent; carried to `wire-walking-skeleton-demo` row 9 (ADR-0034, m-2843/m-2893). Not a defect of this slice |

### Deferred / accepted scope (re-confirmed)

- AppSync Events provisioning, bridge fan-out, Lambda authorizer, and CSP `connect-src` for the `wss://` origin remain with the provisioning change (`wire-walking-skeleton-demo` row 9; ADR-0034; m-2843/m-2893). With `VITE_APPSYNC_EVENTS_URL` unset the app opens no socket: static stale banner from first load (`data-reason="not-configured"`) + ≤ 30 s poll (asserted).
- Milestone-jeopardy producer reconciliation remains deferred; UI is display-only over the projection value.

## Mode `code` checklist (post-F-1)

### Access (authn / authz / least privilege)
- Every API call goes through the generated `openapi-fetch` clients with the auth wrapper; token attached from the in-memory provider; no hand-built URLs.
- Studio screens gated by `RoleGate` (`orderOperations`/`admin`, legacy `order-operations` alias normalised); gate miss mounts nothing → zero reads/subscriptions (258-suite assertion). API Cedar remains the enforcement.
- Portal status view: no extra client role gate (as designed); enforcement is API assigned-customer row-scoping; downstream site/milestone reads disabled until the project read succeeds.
- Live subscriptions: `orderChannel`/`projectChannel`/`userChannel` validate segments; invalid → `null` → no `subscribe` frame; no socket without a token; `wss://` only.
- No infra/IAM change; least-privilege deferred and pinned.

### Input handling
- Order-id form: trim + `^[A-Za-z0-9_-]{1,128}$`, inline `role="alert"` error, no navigation/request on invalid (14 cases tested).
- Channel segments: strict AWS pattern; rejected values produce no subscription.
- Confirmed `POST /falloutTask/{id}/actions` body `{ action }` only (closed enum) + `Idempotency-Key` header, verified in F-1 tests after the refactor.
- No `eval`/`exec`/`new Function`; no SQL/command/template evaluation in the browser; no JSONata/templating reachable from untrusted input.
- React text nodes everywhere for server/event text; no `dangerouslySetInnerHTML` in production source (grep + source-walk tests, re-run).
- **Advisory SEC-1:** route param `$orderId` is not re-validated before being passed to the generated client `params.path.orderId` (unchanged by F-1; see findings).

### Secrets
- No new secret; frontend reads only non-secret `VITE_APPSYNC_EVENTS_URL` + API base URLs (`config.ts` both apps). No `*KEY*` env; no API key assignment anywhere in the three source roots.
- Tokens in memory only (`cognito.ts`/`AuthProvider.tsx` unchanged); `sessionStorage` limited to transient PKCE verifier/state; never `localStorage`.
- No token/header logging in the transport or event modules; error banners show reason + correlation id only.
- New docs reference secret **names/paths** only, never values; no credential/env file opened.

### Dependencies / audits
- `npm audit --omit=dev` on `@galaxy/ui-kit`, `@galaxy/studio`, `@galaxy/project-portal`: **0 vulnerabilities each** (re-run this round).
- Lockfile delta (unchanged since prior round) adds only the ui-kit `@tanstack/react-query` peer/dev declaration of an already-installed workspace version.
- `pip-audit`: SKIP — no Python changed.

### Frontend (tokens / HTML / CSP)
- No tokens in `localStorage`; `sessionStorage` transient PKCE only.
- No `dangerouslySetInnerHTML` in production source; all projection/event/error/banner text rendered as React text nodes.
- Token sent only in `Authorization` to the fixed API base and in the AppSync subprotocol/`authorization` object over `wss://`, never in a URL query.
- CSP: no CSP/infra change in this slice; `connect-src` for the AppSync `wss://` origin carried to the provisioning change (deferred, not a defect here).

### Agents / AI features
- N/A — no agent, MCP tool, model profile, chat panel or eval set in this slice (design › Agents and MCP). Nothing to verify.

## Findings

| ID | Severity | Disposition | Status | Owner | Location | Explanation | Fix guidance |
|---|---|---|---|---|---|---|---|
| SEC-1 | minor | advisory | Open (unchanged by F-1; non-blocking) | frontend-developer | `apps/studio/src/features/order-operations/OrderDetailScreen.tsx:115-133` | The `$orderId` route param is read via `useParams` and passed straight to `useOrderPlanLookup`, `useOrderStatus`, `useOpenFalloutTasks` (and `subscribeOrder`) without re-validating against `ORDER_IDENTIFIER_PATTERN`. TanStack Router decodes `%2e%2e` → `..`; `openapi-fetch` encodes path params with `encodeURIComponent`, which leaves `.` unencoded, so `/orderStatus/..` normalizes to the orchestration base path on the same origin. Impact is low: same origin, the caller's own token, the response is rendered only from the authorized API, and the subscription is already guarded by `orderChannel` (returns `null` for invalid segments). Threat-model T1 intends "invalid → no navigation/request/no subscription"; the open-by-identifier form does this, the direct route does not. | In `OrderDetailScreenContent` (or the route component), early-return / render `order-not-found` with no queries and no subscription when `!ORDER_IDENTIFIER_PATTERN.test(orderId)`. Reuse the shared pattern constant. |
| SEC-2 | nit | advisory | Open (unchanged by F-1; non-blocking) | frontend-developer | `apps/studio/src/lib/events/invalidation.ts:85,117` | `push('orderPlans')` invalidates the `['orderPlans']` family; TanStack Query default partial matching also refreshes `['orderPlans','order',<anyOrder>]` lookups, so a `po-2` event causes an extra **authorized** re-read of `po-1`'s lookup. No data exposure (mapped-key list contains no `po-1` key; re-read is scoped and Cedar-authorized). | Optional: exact invalidation for the list key, or a distinct lookup key prefix. |
| DEF-1 | minor | advisory (pre-existing) | Open, non-blocking | frontend-developer | `apps/project-portal/src/test/queue.test.tsx:50` | Confirmed as reported in the refreshed `factory/test-report.md`: timing-fragile assertion in an untouched pre-existing test under the coverage run. Not security-relevant, not introduced by this change. | None for security. |
| DEF-2 | minor | advisory (pre-existing) | Open, non-blocking | backend-developer | `services/identity-access/tests/**` (untouched) | Confirmed: ruff I001 on untouched Python files; no security implication; no Python changed. | None for security. |
| DEF-3 | minor | advisory (pre-existing) | Recorded this round (from F-2) | frontend-developer | `apps/project-portal/src/test/oversightOverdue.test.tsx:46-48` | Confirmed as reported: pre-existing Portal timing flake (same class as DEF-1); configured suite passed 167/167 in this run. Not security-relevant, not introduced by this change. | None for security. |

**F-1 (code-review major, fixed):** verified fixed and security-neutral (see "F-1 fix — security assessment"); no new finding raised.

No blocker or major findings.

## Residual risk

- Threat-model S3/TB3/TB4, D2 and E3 are **pinned and deferred**: live-channel security (AppSync Event API connect/subscribe `AWS_LAMBDA` + API_KEY publish, Lambda authorizer per-channel Cedar, bridge least-privilege IAM) depends on the provisioning change implementing design L640–641 and threat-model §7 exactly, including the ADV-2 carry-forwards. Until then, no endpoint is configured and no socket opens — the shipped behavior is the no-live leg (stale banner + ≤ 30 s poll).
- F-9 (provisioning contract): one event id delivered on two channels can suppress the second channel's invalidation (liveness only, ≤ 30 s poll converges; no data exposure) — pinned for `technical-designer` in the provisioning contract.
- CSP `connect-src` for the AppSync `wss://` origin is a provisioning-change item.
- SEC-1 is a low-impact hardening gap; SEC-2 is a harmless extra re-read.

## Final verdict

**PASS** — no blocker or major findings after the F-1 fix. The F-1 delta (banner state lifted into `useFalloutActions`/`FalloutActionBanner`, controlled `actions` prop, screen-owned banner, two regression tests) is security-neutral: no change to authn/authz, input handling, idempotency or fail-closed PONR behavior, and no new unsafe HTML, storage, logging, API-key or secret material. Every in-scope threat-model mitigation (S1–S6, T1–T6, R1–R2, I1–I7, D1–D2, E1–E3, ADV-1, ADV-3) remains implemented and verified by the code and the fresh checks above (digest `de38c716…` identical before/after; security 9/9, ui-kit 122/122, studio 258/258, portal 167/167; `npm audit` 0 for the three packages; protected paths untouched). ADV-2 and the deferred authorizer/bridge/Event API controls are confirmed carried to the provisioning change. SEC-1 (minor) and SEC-2 (nit) remain advisory and non-blocking; DEF-1/DEF-2/DEF-3 are confirmed pre-existing and non-security-relevant.

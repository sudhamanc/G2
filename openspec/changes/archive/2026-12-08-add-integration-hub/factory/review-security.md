# Security review: add-integration-hub (code stage)

- **Stage:** review-security (mode `code`, after tests pass) · **Author:** security-reviewer · **Date:** 2026-12-07
- **Verdict:** **PASS** — no blocker or major findings. Three **minor** findings (SR-01…SR-03) are listed
  for a future hardening pass; none blocks this change per the verdict rules (minor-only → PASS).
- **Inputs reviewed:** the files-changed list in the handoff (all of `services/integration-hub/src/integration_hub/`,
  `packages/py-common/src/galaxy_common/secrets.py`, `infra/lib/{integration-hub-stack,integration-hub-stub-stack,identity-stack}.ts`,
  `tests/security/`), `factory/threat-model.md`, `factory/test-report.md`, AGENTS.md §8.6,
  the `galaxy-integration-hub` skill. git HEAD `4c322c8` (branch `change/add-integration-hub`).
- **Method:** read every changed module; adversarial probes against the SSRF guard, the secret guard and the
  router (runnable evidence below); `npx cdk synth Galaxy-dev-IntegrationHub` (exit 0, no cdk-nag violations);
  `uvx pip-audit` (no known vulnerabilities); `npm audit --omit=dev` (0 vulnerabilities); repo secret grep;
  board threads m-0349/m-0350/m-0351 (IH-01…IH-05) read and their fixes verified in the shipped code.

---

## 1. Threat-model mitigations verified in the shipped code

| # | Mitigation (threat-model ref) | Verified | Evidence |
|---|---|---|---|
| **F-03** | SSRF resolve-validate-pin transport | **Yes** | `ssrf.py`: https-only (`parse_url` L111), userinfo rejected (L113–118, probe: `https://user:pass@host/` → blocked), 443-only (L121–123, probe: `:8443` → blocked), IDNA normalization (L91–96), **all** resolved IPs validated (L174–183), explicit `2002::/16` deny (L47, L144–146; probe: `https://[2002:c0a8:102::]/` → blocked), IPv4-mapped re-validated recursively (L147–149; probe: `[::ffff:169.254.169.254]` → blocked), NAT64 caught by `is_reserved` (probe: `[64:ff9b::169.254.169.254]` → blocked), metadata address blocked end-to-end (probe: `validate_url('https://169.254.169.254/')` → `resolved address is in a blocked range`, **no network request**), socket connects to the validated IP with `server_hostname` SNI/Host preserved (L207–233), fresh resolve+pin per call, no pooling/keep-alive (L247–297), redirects returned not followed (L84, `domain.classify_http_status` 3xx → `target-redirect` non-retryable). Registered-host pinning applied in **both** modes at every call site (`invoke.py` L213–217, `poll.py` L105–109, `receiver.py` L132–134, `registry.py` save-time L341–345). |
| **F-01** | Cedar read gates (customerProjectManager excluded) | **Yes** | `router.py`: every management read calls `_authorize(_VIEW_SYSTEM/_VIEW_MAPPING, …)` (L184, 220, 247, 273, 306, 362, 399, 719) — reads fail closed like commands. `identity-stack.ts` L265–272: the four actions (`manageIntegrationSystem`, `manageMapping`, `viewIntegrationSystem`, `viewMapping`) granted to `integrationEngineer` only; `admin` via `adminFullAccess`; **not** granted to `customerProjectManager` (L255–264 comment + policy set). `galaxy_common/policy.py` is fail-closed (ALLOW-only; deny → 403 + audit; VP error → 503 + audit; audit failure never becomes an allow). Security suite (a) pins a PM token → 403 on every management read. |
| **F-02** | Queue-destination validation + scoped grants | **Yes** | Save-time: `registry._check_queue_destination` (L255–280) — SQS queue **URLs rejected** (hub derives the URL, `transports.derive_queue_url` L282–291), destination must match `arn:aws:sqs:<region>:<account>:galaxy-*` / bus name `galaxy-*`, else 400. IAM: `integration-hub-stack.ts` L282–289 — `sqs:SendMessage` on `arn:aws:sqs:<region>:<account>:galaxy-*` and `events:PutEvents` on `…:event-bus/galaxy-*` — exactly the validated patterns. Security suite (b) pins off-pattern destinations → 400. |
| **F-04** | OAuth token-endpoint pinning | **Yes** | Save-time: `_check_token_url_pinned` (registry L243–252) pins `auth.tokenUrl`/`callback.tokenUrl` to the registered `baseUrl` host. Per call: `receiver._verify_oauth_bearer` (L107–160) re-runs `ssrf.validate_url(tokenUrl, registered_host=base_host)` and fetches through the SSRF-guarded `PinnedHttpClient`; `transports.resolve_auth_headers` fetches the client-credentials token through the same guard. Security suite (d) pins off-host tokenUrls → 400 + per-call re-check. |
| **F-05** | Upload guards | **Yes** | `onboarding.py`: 1 MiB cap checked **before** parsing (L156–157), `yaml.compose` node-graph walk with memoized expanded-size + depth guards rejects billion-laughs before `safe_load` materializes it (L93–140), OpenAPI 3.x shape check (L143–151), retrieval serves the upload format's explicit content type (`application/yaml`/`application/json`, never `text/html`) + `X-Content-Type-Options: nosniff` (L302–328, `router.content_handler` L721–728 — the custom handler reproduces the factory's correlation/parse/auth/authorize guarantees explicitly). Security suite (e) pins oversize + alias bomb + content headers. |
| **F-06** | callbackId durable-only | **Yes** | `invoke.py` L323–333: `callbackId` honored only when `caller.mode == 'durable'` (mode resolved from `hub_caller` at invoke time, `_caller_row`); http-mode callers get a warning log `callbackId-ignored-http-caller`, the id is never stored, never routed. `delivery.route_completion` (L103–144) routes the durable completion **only** for rows whose `mode` came from `hub_caller` — an http-mode row never completes a durable wait. Security suite (f) pins the rule. |
| **F-07** | API Gateway throttling | **Yes** | `integration-hub-stack.ts` L175–182: stage default 100 rps / 200 burst; per-route `POST /callbacks/{systemId}` 20/40 (the tightest — the receiver's lookup-before-auth ordering), `/invoke` + `/poll` 50/100, management `{proxy+}` 50/100. `GalaxyHttpApi` builds an L1 `CfnStage` with `RouteSettings` when `routeThrottles` is set (construct L111–126). `cdk synth` exit 0, cdk-nag clean. |
| **F-08** | Test-call audit | **Yes** | `onboarding.create_test_call` (L346–395) runs the identical invoke pipeline (`for_test_call=True`, steps 1/4–10, no correlation registration) and writes an audit record on **every** path (success, business failure, TmfApiError): structured log `event: hub.testCall` with actor/systemId/operation/outcome/correlationId + `HubTestCall` metric (L405–425). Role-gated (`manageIntegrationSystem`, router L409) and idempotency-required. |
| **TM-IH-03** | No JWT fallback on the callback receiver | **Yes** | `receiver.py` has exactly two authentication legs — `hmac-sha256` (L67–96) and `oauth-bearer` (L107–160); anything else → 401 (L192–197). No JWT/Cognito path exists anywhere in the receiver. `router.callback_handler` is `exempt=True` from the factory's JWT auth **by explicit decision** (router L763–768) — the receiver IS authenticated, by per-entry signature/token inside the core. A user JWT fails HMAC verification (security suite (g) pins this). |
| **TM-IH-25** | PATCH mass-assignment closed allow-list | **Yes** | `registry.PATCH_ALLOW_LIST` (L54–69) — 12 mutable fields; read-only `version`/`healthStatus`/`id` **excluded**; unknown key → 400 (L564–566), `null` rejected (L567–569), arrays replaced wholesale; the merged patch re-runs **every** save-time check including the SSRF guard on a new `baseUrl` (L575–595). Security suite (i) pins read-only keys → 400. |
| **TM-IH-01** | Callback HMAC + replay window | **Yes** | Canonical string `"<timestamp>.<raw body>"` over raw bytes (receiver L93), `hmac.compare_digest` constant-time (L95), 5-minute **two-sided** window `abs(now - ts) > 300` (L86), per-entry secret fetched per call (no cache → rotation propagates), missing/malformed headers → 401. Exactly-once completion is the conditional `state='pending'` write (`correlation.py` L315–345) — any replay within or after the window is a `duplicate` no-op. |
| **TM-IH-09** | Principal-scoped idempotency | **Yes** | `galaxy_common/idempotency.py`: effective key `{handler}#{principal}#{sha256(key)}` over the **verified** principal (TM-01); the seam wraps with `seam_persistence` whose `save()` deletes the record on a `failed` business outcome (invoke L94–133) — a failure does not consume the key. |
| **Secrets** | ARN-only, no leaks | **Yes** | Registry stores ARNs only; inline secret keys → 400 `InlineSecretValue` (registry L73–75, L219–226, checked on the **raw** payload before the closed-schema parse); `secretArn` must live in the hub namespace (L229–240); IAM `GetSecretValue` scoped to `secret:galaxy/dev/integration-hub/registry/*` (stack L272–277) + explicit receiver-secret ARNs (L293–300, L415–422); `assert_no_secrets` on the idempotency-stored response (delivered gateway) and `RedactionFilter` on every log record; the hub emits no events (D13) and has no step results — no event/step-result leak path. Repo grep `(api[_-]?key|secret|password|token)\s*[:=]` over the changed files: only ARN templates, regex definitions and function signatures — **no secret values**. `tests/security/test_secret_inspection.py` proves no secret value exists in domain data, code, config or CFN outputs. |
| **Access (all routes)** | authN on every route | **Yes** | Management: Cognito JWT (factory `authenticate`, TM-02 ordering) + fail-closed Cedar on every operation. Seam `/invoke` `/poll`: JWT/M2M bearer + `hub_caller` gate by verified `client_id` (`enabled=true` → else 403 `CallerNotRegistered`, router L425–452); a **user** token's `sub` never matches a `hub_caller` row → 403; an M2M client on the management API fails Cedar (`principal is User` guard) → 403. Receiver: per-entry HMAC/OAuth (above). No anonymous endpoint. |
| **IAM least privilege** | cdk-nag clean | **Yes** | `npx cdk synth Galaxy-dev-IntegrationHub` exit 0, no nag violations. Router role: DSQL (cluster), VP (store ARN), the two hub tables, the shared idempotency table (all five verbs — the m-0015 lesson), the OpenAPI bucket, registry-secret namespace, `galaxy-*` queue/bus, receiver secrets. Health sweeper: DSQL + registry namespace only (no VP, no DynamoDB, no receiver secrets). Delivery sweeper: correlation table + DSQL + receiver secrets only. Stub: its own secret only. Suppressions all carry written reasons (APIG4 handler-side auth, DDB3 dev PITR, S1, L1 Python 3.13, IAM4, IAM5 namespace wildcards, Scheduler/CR framework internals). |
| **Input handling** | validation at boundaries | **Yes, with SR-01** | Pydantic v2 `extra="forbid"` on every wire model; parameterized SQL only (`repository.py` — fixed literals + `%s`, f-strings only for column-list constants); no `eval`/`exec`; JSONata is a pure data-only evaluator with `timeout`/`stack`/`sequence` guardrails (the timeout preemption is pinned by `test_runaway_expression_raises_d1012_under_timeout` + `test_slow_expression_trips_the_timeout_with_no_partial_payload`); query filters validated against the contract enums/`maximum`/`minLength` (IH-03/04/05 fixes verified in `router.py` L89–160). **Exception:** SR-01 below. |
| **Dependencies** | audits | **Yes** | `uvx pip-audit`: **No known vulnerabilities found** (skip reasons are the local `galaxy-*` workspace packages). `npm audit --omit=dev`: **0 vulnerabilities** (the 22 dev-tool findings via `openspec → skills → tar` are dev-only and pre-existing; `--omit=dev` is clean). |
| **Frontend** | tokens / CSP / innerHTML | **N/A** | This change ships no UI (`apps/**`, `packages/ui-kit`, `packages/api-clients` untouched). Grep for `localStorage`/`sessionStorage`/`dangerouslySetInnerHTML`: no matches. |
| **Agents** | tool allowlists / untrusted content | **N/A** | No ADK agents in this change (proposal scope; TM-IH-26 carry-forward: the future onboarding agent's only write path is `proposed`-status mappings, human-activated — the `proposed → active` gate is enforced in `mappings.py` and pinned by `test_proposed_mapping_is_not_used_by_calls`). |

### IH-01 ARN exemption — does it weaken the guard? **No.**

Verified by direct adversarial probe against the shipped `secrets.py` (commit `490b7a4`):

- Real secret values (`password=`/`token=`/`api_key=` KV strings) → **still caught**.
- AKIA/ASIA access-key ids → **still caught** (the AKIA pattern is not exempted).
- Bearer tokens → **still caught**.
- Secrets smuggled **next to** an ARN (`"<arn> password=…"`, `"password=… <arn>"`) → **still caught**
  (the whole string is not a fullmatch ARN, so the exemption never applies).
- A legitimate Secrets Manager ARN → passes (the IH-01 fix; contract scenarios 1/2/36 unblocked).
- `RedactionFilter` still **masks** ARNs in logs — the exemption is confined to `assert_no_secrets`.

The exemption is exact-string (`_ARN_RE.fullmatch`), skips **only** the `key=value` secret pattern, and an
ARN is a structural reference — the same reasoning as the pre-existing URL exemption from the bare-token
pattern. The guard is not weakened.

### IH-06-obs ruling — **ACCEPTABLE, no hardening required.**

The observation (test-report.md, board m-0349/m-0357): a string that is *both* a well-formed ARN *and*
carries a `password=`/`token=` KV inside the ARN **resource segment** (e.g.
`arn:aws:secretsmanager:…:secret:password=hunter2`) passes the `assert_no_secrets` backstop (re-confirmed
by probe). Ruling rationale:

1. **The exemption is narrow and correct.** Fullmatch ARN, one pattern skipped, all other patterns and the
   log-redaction filter untouched (verified above).
2. **The edge cannot carry a real secret in a way that matters.** For the string to leak a secret, the
   secret value would have to sit inside the ARN's resource segment — but then the string is not a
   reference to any real secret (the secret *name* would literally contain `password=`), and the hub never
   stores secret values in any shape. A real secret value is not a well-formed `arn:…` string, so the
   exemption never applies to one.
3. **Unreachable through the integration-hub API.** `_check_secret_arn` (hub-namespace check) and
   `_check_inline_secrets` (inline-key rejection) both run **before** the backstop on every registry
   write, and the hub emits no events (D13) — there is no outbox path either.
4. **Consistent with the module's documented posture.** `secrets.py` records the accepted limitation TM-03:
   pattern-based detection is not exhaustive; the guard is fail-closed (false positives block the write).
   This edge is a narrow false-negative inside that documented envelope.
5. **Hardening would cost more than it buys.** Excluding `=` from the ARN resource character class would
   reject legitimate Secrets Manager names containing `=` (allowed by the service), trading a documented
   non-exhaustive limitation for a functional regression.

**Ruling: acceptable as-is. No finding, no fix required.** Recorded here as the security-reviewer's
answer to the test-engineer's awareness raise (board reply on m-0349).

---

## 2. Findings

All three findings are **minor** — contained, fail-closed, no data exposure, no auth/authz bypass. Per the
verdict rules (minor-only → PASS) they do not block this change; they are recorded for a future hardening
pass and posted to the board (one message each, owner `backend-developer`).

### SR-01 (minor) — user-supplied URL/expression edge cases surface as TMF 500 instead of 400

**Files:** `services/integration-hub/src/integration_hub/ssrf.py:121`,
`registry.py:336–339` + `registry.py:243–252`, `receiver.py:220–225` (+ the same evaluation catch-sets in
`invoke.py` L236–245/L282–305 and `poll.py` L160–165).

Two related edges, same class as the fixed IH-02 (user input must never produce a 500):

1. **Malformed port.** `parse_url` accesses `parts.port` (ssrf.py L121) outside the `urlsplit` try —
   `urlsplit` does not validate the port, and `.port` raises a raw `ValueError` for e.g.
   `https://host:abc` (probe-confirmed). `validate_entry_payload` and `_check_token_url_pinned` catch only
   `SsrfBlockedError`, so a `baseUrl`/`tokenUrl` with a non-integer port propagates to the handler factory
   and is contained as a TMF **500** instead of 400 `InvalidInput`.
2. **`externalRefPath` is not compile-validated at save time.** Mapping expressions are compile-validated
   (`compile_expression`), but an operation's `externalRefPath` is only checked for presence
   (registry L409–416). A saved non-compilable path (e.g. `!`) makes the receiver's step-3 evaluation
   raise `InvalidMappingExpressionError` — which the receiver/invoke/poll evaluation catch-sets do **not**
   catch (they catch only `MappingTimeoutError`/`MappingEvaluationError`) → contained **500** on the
   callback/invoke path. Reachable only by an authorized integration engineer saving the entry, and only
   triggered by a validly-signed callback (an attacker without the HMAC secret cannot reach step 3).

**Impact:** none security-wise — both are contained, fail-closed, leak nothing (the 500 body is the generic
TMF `InternalServerError`). Robustness/contract-conformance drift (AGENTS.md §8.1: invalid input → 400).

**Fix guidance (owner backend-developer):** (1) wrap the `parts.port` access in `parse_url` and raise
`SsrfBlockedError` (or broaden the registry-boundary `except` to `ValueError`); (2) compile-validate
`externalRefPath` at save time like mapping expressions (preferred — the receiver then never sees a
non-compilable path), or add `InvalidMappingExpressionError` to the evaluation catch-sets. Pin both with
strict tests (malformed-port create → 400; malformed `externalRefPath` save → 400).

### SR-02 (minor) — `_check_secret_arn` uses a substring check where the IAM grant is a prefix

**File:** `services/integration-hub/src/integration_hub/registry.py:229–240`.

The app check is `namespace not in arn` (substring **anywhere**), while the IAM `GetSecretValue` grant is
prefix-based (`arn:aws:secretsmanager:<region>:<account>:secret:galaxy/dev/integration-hub/registry/*`,
stack L272–277). An ARN with the namespace embedded mid-string (e.g.
`…:secret:evil/galaxy/dev/integration-hub/registry/cosmos/x`) passes the app check but fails IAM — so the
effective boundary holds (defense-in-depth: IAM is the control), but the app check is weaker than the grant
it is meant to mirror, and a mid-string match would surface as a retryable `connection-error` (GetSecretValue
AccessDenied) rather than a clean 400.

**Impact:** not exploitable (IAM enforces the real boundary; creating an out-of-prefix secret requires
Secrets Manager write access the hub does not have). Conformance/clarity nit.

**Fix guidance (owner backend-developer):** tighten to a prefix check —
`arn.startswith(f"arn:aws:secretsmanager:{region}:{account}:secret:galaxy/dev/integration-hub/registry/{system_id}/")`
(the region/account are already in `HubConfig`), so the app check matches the IAM boundary exactly.

### SR-03 (minor) — the completion poster follows redirects and accepts `http://` callback URLs

**File:** `services/integration-hub/src/integration_hub/deps.py:242–255` (`_default_poster`).

`urllib.request.urlopen` (a) **follows redirects** — a 301/302/303 from the caller's endpoint re-requests
via GET (307/308 preserves the body), so a redirect could re-send the signed completion body to the
redirect target; and (b) accepts `http://` URLs, so an `http` `callback_url` would send the HMAC-signed
body in cleartext. Mitigating context: `callback_url` is **deploy-time data** (`hub_caller`, CDK-seeded,
no runtime write path — threat model §2.1), and the caller components are trusted internal services, so
the exposure requires DSQL write access (which would allow changing `callback_url` directly anyway).

**Impact:** low — defense-in-depth only; no runtime attacker-controlled path to the URL.

**Fix guidance (owner backend-developer):** in `_default_poster`, reject non-`https` URLs (return `(0, b"")`
→ the sweeper's bounded retry + `HubDeliveryExhausted` path) and disable redirect-following (a custom
`urllib.request.HTTPRedirectHandler` that raises, or `http.client` like the SSRF transport). Optionally
validate `callback_url` is https at seed time (the deferred D16 `hub_caller` seed).

---

## 3. Checks performed (summary)

| Check | Result |
|---|---|
| AuthN on every route (incl. callbacks, seam, simulators/stub) | **Pass** — see §1 "Access". The stub target is test-scoped, unauthenticated at the gateway **by design** (D15, written cdk-nag reason), carries no data, and is retired when the change-8 simulators land. |
| Authorization (Cedar fail-closed, read gates, hub_caller gate) | **Pass** — F-01 verified; user tokens cannot use the seam; M2M clients fail Cedar on management. |
| Input validation at every boundary | **Pass with SR-01** (minor). |
| Parameterized SQL only | **Pass** — `repository.py` fixed literals + `%s`; no f-string/concat SQL. |
| No `eval`/`exec`; safe deserialization; JSONata sandboxed | **Pass** — JSONata pure data-only evaluator, guardrails pinned by tests; `yaml.safe_load` under the F-05 alias/depth guard; no pickle/`eval`. |
| Secrets: ARN-only, no leaks (code/env/logs/events/step results/repo) | **Pass** — see §1 "Secrets"; repo grep clean; `assert_no_secrets` + `RedactionFilter` verified; IH-01 exemption verified not weakened; IH-06-obs ruled acceptable. |
| Model/registry API keys never returned by any API | **Pass** — `to_resource` returns `secretArn` references only; secret values are fetched inside the transport call and never logged or echoed (transports L118–126, receiver L91–92, delivery L63–70). |
| Dependencies (`pip-audit`, `npm audit --omit=dev`) | **Pass** — no known vulnerabilities; 0 prod npm vulnerabilities. |
| Frontend (tokens in localStorage, CSP, innerHTML) | **N/A** — no UI in this change. |
| Agents (tool allowlists, confirmation, untrusted content) | **N/A** — no agents in this change; carry-forward recorded (TM-IH-26). |
| IAM least privilege (`cdk synth` + cdk-nag) | **Pass** — synth exit 0, no violations; scoped grants per function; written suppressions. |
| Threat-model mitigations F-01…F-08 + TM-IH-03/25 | **Pass** — all verified in §1. |

---

## 4. Verdict

**PASS.** Every threat-model mitigation (F-01…F-08, TM-IH-01/03/09/25, the secrets posture) holds in the
shipped code; the IH-01 ARN exemption does not weaken the secret guard; IH-06-obs is ruled acceptable
(§1). The three findings are minor (SR-01…SR-03) — contained, fail-closed, no security impact — and are
listed for a future hardening pass per the verdict rules (minor-only → PASS). Board: one message per
finding posted to `@backend-developer`; the IH-06-obs awareness raise answered in-thread on m-0349.

---

## 5. Re-review addendum — post-review security surface (final security PASS)

**Scope:** the security-reviewer's independent check of the security-relevant infra changes that landed
after the original §4 PASS (54c3694 + e44b4e1 + e32581f hub_caller seed; fa493a3 Cedar paren fix;
d4dedaa simulator Scan grant; 3c036b4 seam flip). The original findings SR-01…SR-03 are NOT re-litigated.
Board: no open threads addressed to security-reviewer at review time.

### 5.1 hub_caller seed IAM (54c3694 → e44b4e1 → e32581f)

**Clean.** The seed Lambda (`infra/lambda/integration-hub-seed`) carries exactly one inline grant —
`dsql:DbConnect` + `dsql:DbConnectAdmin` on the cluster ARN (hub-seed-stack.ts:115-118) — plus the
standard AWS-managed logs policy; no Secrets Manager, DynamoDB, VP, SQS or events grants. The handler
never touches a secret VALUE: `receiver_secret_arn` is an ARN reference in env only, the upsert is
parameterized (`%s`), config validation is fail-closed, and the CFN `Data` response carries only
status/component/mode (handler.py:187-194). No confused-deputy path: `hub_caller` has no runtime write
path by design (handler.py:18-20), so the seeded callback URL + secret ARN stay deploy-time CDK-owned
configuration. The router and delivery-sweeper `GetSecretValue` grants are deterministic ARNs built from
the stack's own region/account tokens over `secret:galaxy/dev/inventory-sync/callback-hmac-*`
(integration-hub-stack.ts:307-312, 442-447) — the wildcard cannot reach outside the inventory-sync
receiver namespace, and the health sweeper keeps registry-namespace-only scope. `GALAXY_HUB_AUDIENCE_CLIENT_IDS`
is wired from the same `ComponentIdentities.inventorySyncClientId` the seed uses (bin/galaxy.ts:375, 446),
so the audience gate and the seeded caller id cannot drift.

### 5.2 fa493a3 — inventorySubmitUpdate Cedar paren fix

**Restores, does not broaden.** The fixed statement is
`(principal is User && principal.roles.contains("order-operations")) || principal == Client::<submitter>`
— exactly the intended grant; the removed `)` was a syntax error (final depth −1), not a scope
expansion. The new jest paren-balance guard covers all three Cedar statements, so a future syntax slip
fails at test time rather than deploy.

### 5.3 d4dedaa — dynamodb:Scan on the simulator state table

**Scoped correctly.** The Scan verb is added to the simulator role's existing statement whose
`resources` is `[stateTableArn]` only — no wildcard, no other tables, no `index/*`. The table holds
synthetic simulator run state, so a full-table Scan for `POST /_sim/inventory/reset` is proportionate.

### 5.4 Seam flip (3c036b4) — inventory-sync → hub M2M bearer path

**Clean.** All three functions (API, consumer, sweeper) set `GALAXY_HUB_SEAM=http` + `GALAXY_HUB_URL`
from the hub's `apiEndpoint` output. The token provider (services/inventory-sync/.../m2m.py) reads the
client secret from Secrets Manager at run time, exchanges it at the Cognito token endpoint, caches only
the access token (55 min, in-memory), and never logs, caches or returns the secret; the error path does
not echo the request body. `GetSecretValue` scope stays split per TM-IS-04: the API function holds the
m2m + callback-hmac scopes; consumer and sweeper hold the m2m scope only
(inventory-sync-stack.ts:388-392, 510-513, 576-579). Repo grep for hard-coded key/secret/password
assignments: clean.

### 5.5 Re-review verdict

**PASS.** No new findings. The post-review infra changes preserve the original security posture:
least-privilege seed IAM, namespace-scoped deterministic secret grants, a Cedar grant restored (not
broadened), a table-scoped Scan grant, and a secret-free M2M bearer path. The change's final security
verdict on the delivered code is PASS.

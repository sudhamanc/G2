# Security review — add-web-hosting

- **Stage:** review-security (code mode)
- **Verdict:** **PASS** — no blocker or major finding; advisory minors only
- **Reviewer:** security-reviewer
- **Date:** 2026-12-30
- **Run:** `d47d749f-8df7-426f-8b9c-6c0073a21333`, attempt 1
- **Checkout:** `add-web-hosting`, HEAD `69776468` (implementation on `main` is
  commits `4ba9e31b`, `e9c5b3fc`, `9f9d90ac`; the TM-1 fix is branch commit
  `2549e9a9`)
- **Implementation digest:** `18d438249ab6c6d520951c6f3a63bd9eecf8c7e07c270f2036aafbc21057d41c`
  — matched the assigned digest before review and after review (implementation
  unchanged during verification)
- **Test run:** `61f220a2-ef61-4f9b-b0fe-f15a88d0eac5:1` (echoed from the assignment)
- **Inputs reviewed:** `factory/threat-model.md` (cycle 2, PASS), `factory/test-report.md`,
  `factory/deploy-report.md`, `design.md`, `proposal.md`, `specs/studio/spec.md`,
  `specs/project-portal/spec.md`, ADR-0048, `docs/demo/add-web-hosting.md`,
  `docs/runbooks/deploy-dev.md` §4a, and the hosting implementation listed in §9.
- **Concurrent sibling:** code-reviewer run `05dc08b6` reviewed the same change in
  parallel; neither reviewer edited code. Only this report was written.
- **Scope note:** roadmap row 8d (live updates) is out of scope and accepted as
  not configured (apps poll every 30 s, ADR-0047). The live hosted document
  upload is a release-time check (runbook §4a) and is treated as pending, not a
  defect by itself.

---

## 1. What this review covered

The change was implemented and deployed outside the factory and merged to `main`,
so the branch diff does not show the three hosting commits. Both were reviewed:

- **(A) Implementation on `main` (`4ba9e31b`, `e9c5b3fc`, `9f9d90ac`)** — read at
  HEAD and inspected with `git show`: `infra/lib/web-hosting-stack.ts`,
  `infra/lib/web-origins.ts`, `infra/lambda/web-firewall/**`,
  `infra/lib/identity-stack.ts`, `infra/lib/project-management-stack.ts`,
  `infra/lib/orchestration-stack.ts`, `infra/bin/galaxy.ts`,
  `infra/test/web-hosting-stack.test.ts`, `apps/{studio,project-portal}/{index.html,public/runtime-config.js,src/lib/auth/config.ts,src/test/runtimeConfig.test.ts}`,
  the two UI files that switched to `appEnv()` (`HierarchyPanel.tsx`,
  `UmbrellaCockpitScreen.tsx`), `scripts/release.mjs`, `scripts/smoke-test.mjs`,
  ADR-0048, docs, `openspec/changes/add-web-hosting/**`.
- **(B) Branch changes since `main`** — `git diff main --stat`: the TM-1 fix
  `services/project-management/src/project_management/deps.py` + `tests/test_deps.py`,
  `design.md`, `infra/test/web-hosting-stack.test.ts` (new scenario tests and the
  no-wildcard assertions), `infra/lambda/web-firewall/tests/test_handler.py` (8 new
  tests), `docs/demo/add-web-hosting.md`, `docs/runbooks/deploy-dev.md` §4a,
  `CHANGELOG.md`, factory records.

**Not touched by the change (re-verified against the file list):** no API
contract, no AsyncAPI event, no table, no durable execution, no queue/topic/DLQ,
no agent or MCP tool, no simulator, no connector, no new data store, no secret.
No API stack's CORS was changed; no new npm or Python dependency was added (the
web-firewall Lambda pins `boto3>=1.35,<2`, already in the workspace lock).

---

## 2. Trust boundaries and entry points (re-verified)

| # | Boundary | What this review confirmed in the code |
|---|---|---|
| TB1 | Internet ↔ the two CloudFront distributions (`d3ilccxboutahx.cloudfront.net`, `d1c89ifg7dyng9.cloudfront.net`) | One web ACL (`galaxy-dev-web`) attached to **both** distributions (`WebACLId: Fn::GetAtt WebFirewall.Arn`; `web-hosting-stack.ts:233`). App shell is public content; default behavior is `redirect-to-https`; API behaviors are `https-only` (`web-hosting-stack.ts:220,227`). No `CustomErrorResponses` on either distribution (synthesized). |
| TB2 | Browser ↔ component APIs through the app origin (`/tmf-api/*`) | Every API behavior: `cachePolicy = CACHING_DISABLED` (`4135ea2d-6df8-44a3-9df3-4b5a84be39ad`), `originRequestPolicy = ALL_VIEWER_EXCEPT_HOST_HEADER` (`b689b0a8-53d0-40ab-baf2-68738e2966ac`), all seven HTTP methods, HTTPS-only origin with `TLSv1.2`, **no** response-headers policy (advisory TM-3), **no** viewer function attached. The viewer function is on the **default** behavior only (`web-hosting-stack.ts:230`; synthesized `FunctionAssociations` on cache behaviors empty). `Authorization`, `Idempotency-Key` and query strings are forwarded because only `Host` is excluded; the origin receives its own Host. `Host` cannot be poisoned from the viewer. |
| TB3 | Browser ↔ Cognito hosted UI | PKCE S256, random `state` compared against `sessionStorage` before the token exchange (`cognito.ts:36-64,135-149`; `AuthProvider.tsx:127-157`); redirect URI is `${window.location.origin}/`, an exact match to the registered `${STUDIO_ORIGIN}/` and `${PORTAL_ORIGIN}/` (`apps/*/src/lib/auth/config.ts:46,29`; `identity-stack.ts:152`); `sessionStorage` holds only verifier/state and removes them on use; tokens in memory only. |
| TB4 | Browser ↔ documents bucket via presigned PUT/GET | Bucket private (BPA all four flags, TLS-only deny; existing `project-management-stack.ts:737-752`); CORS allows only `PORTAL_ORIGIN`, GET/PUT (`:743-748`); browser CSP `connect-src` names the exact virtual-hosted host (`web-hosting-stack.ts:62,80,188`); `deps.get_s3()` pins virtual-hosted addressing (`deps.py:185-190`), so presigned PUT/GET are on that host (reproduced, §4 item 7). |
| TB5 | us-east-2 stack ↔ WAF API in us-east-1 | Custom resource `Custom::GalaxyWebFirewall` (`web-hosting-stack.ts:116-124`) calls `wafv2` in `us-east-1` with `Scope=CLOUDFRONT` (`handler.py:21-22,69-73`). No `AWS::WAFv2::*` resource and no CloudFormation call in us-east-1 (synthesized template has no WAF CFN resource; the only us-east-1 strings are the WAF resource ARNs in the Lambda role policy). IAM role policy (synthesized): `ListWebACLs` on `*`; `CreateWebACL`/`UpdateWebACL` on `…:global/webacl/galaxy-dev-web/*` + `…:global/managedruleset/*/*`; `DeleteWebACL`/`TagResource` on `…:global/webacl/galaxy-dev-web/*` only (`web-hosting-stack.ts:105-113`). |
| TB6 | Release script ↔ app buckets | `scripts/release.mjs:180-187` builds both apps before synth. `BucketDeployment` writes only into the two app buckets; the real `/runtime-config.js` source is extracted **after** the app files (verified in aws-cdk-lib's deployment handler: sources are extracted in list order into the same directory), so the hosted build's placeholder is overwritten by the stack-generated config. The CDK internal deployment role is acknowledged (`web-hosting-stack.ts:88-92`) — residual, §6. |
| TB7 | CloudFront ↔ API Gateway origins | Origins are the fixed API Gateway hostnames taken from CDK tokens (`Fn::Select`/`Fn::Split` on the stack exports, `web-hosting-stack.ts:215`; `bin/galaxy.ts:996-1014`); no caller-supplied URL; HTTPS-only, TLS ≥ 1.2 (synthesized `CustomOriginConfig`). |

**Not present (re-checked):** no inbound callback/webhook, no CPQ M2M surface, no
integration-hub outbound call or simulator, no agent/MCP tool, no durable
execution, no new queue/table/store, no model API key.

---

## 3. Threat-model mitigations verified

Each required mitigation from `factory/threat-model.md` §5 was re-checked against
the code, the synthesized template and tests run in this session.

| Required mitigation | Verified in this review? | Evidence |
|---|---|---|
| One HTTPS origin per app; HTTP redirected; no plaintext | **Yes** | `web-hosting-stack.ts:220,227`; synthesized `RedirectToHttps`/`https-only`; template tests 285-300. |
| API paths on the same origin; no CORS on APIs | **Yes** | `web-hosting-stack.ts:28-35,73-82,212-221`; template test 162-175, 289-300. |
| API calls never cached across users | **Yes** | `CachePolicyId 4135ea2d-6df8-44a3-9df3-4b5a84be39ad` (= `CACHING_DISABLED`) on all 7 API behaviors in the synthesized template; test 289-300. |
| `Authorization` and `Idempotency-Key` forwarded; API keeps auth | **Yes** | `OriginRequestPolicyId b689b0a8-53d0-40ab-baf2-68738e2966ac` (= `ALL_VIEWER_EXCEPT_HOST_HEADER`); smoke `smoke-test.mjs:802-842` (401 through the distribution, pending live re-run after release). No auth code changed in any component API. |
| API error bodies unchanged | **Yes** | No `CustomErrorResponses` in either synthesized distribution; test 177-182. |
| One web ACL in front of both apps, us-east-1 via the WAF API | **Yes** | Synthesized `WebACLId` on both distributions; `handler.py:21-22`; template test 177-182; firewall tests 159-180. |
| Firewall role may list ACLs and write only `galaxy-dev-web` | **Yes** | Synthesized IAM policy (§2 TB5); template tests 200-239. |
| Firewall rules: 2,000/5 min per address, known bad inputs, common set (body size counts) | **Yes** | `handler.py:24-25,52-66`; firewall tests 111-157; `RULES` verified priority/action/override in code. |
| Buckets readable only by their own distribution | **Yes** | Synthesized: BPA all four flags, SSE-S3, no website config, no CORS on app buckets; OAC `SigningBehavior: always`, `sigv4`; bucket policy = TLS-only `Deny s3:*` for `AWS:*` + `Allow s3:GetObject` to `cloudfront.amazonaws.com` with `StringEquals AWS:SourceArn` to the owning distribution; tests 184-191, 363-419. |
| Security headers: scripts from own origin only, no framing, HSTS, calls to own origin and sign-in | **Yes** | Synthesized `SecurityHeadersConfig`: `default-src 'none'`, `script-src 'self'`, `frame-ancestors 'none'`, `base-uri 'none'`, `form-action 'self'`, `ContentTypeOptions` (nosniff), `X-Frame-Options DENY`, `Referrer-Policy no-referrer`, HSTS 31536000; tests 302-315. |
| Portal may also call the documents bucket (exact host, no wildcard) | **Yes (TM-1 resolved)** | Synthesized portal CSP `connect-src 'self' https://galaxy-dev-users.auth.us-east-2.amazoncognito.com https://galaxy-dev-project-management-documents.s3.us-east-2.amazonaws.com`; studio CSP has only `'self'` + sign-in; no `*.amazonaws.com`, no path-style host (template tests 317-331 also assert this). |
| Settings arrive at run time; one build per environment; no secret in the app | **Yes** | Synthesized `runtime-config.js`: only `VITE_COGNITO_DOMAIN`, `VITE_COGNITO_CLIENT_ID` (imported from Identity, no secret), `VITE_PRODUCT_ORDERING_API_BASE_URL: "/"`; `no-cache`; invalidation on `/index.html` and `/runtime-config.js`; app merge order `import.meta.env` then `window.__GALAXY_CONFIG__` unchanged (`apps/*/src/lib/auth/config.ts:29-31`); runtime-config tests pass in both apps. |
| App addresses are constants, checked by the smoke test | **Yes** | `web-origins.ts:10-14`; `smoke-test.mjs:811-836` compares the live output to the constant; template test 261-265. |
| Sign-in returns to the app's own address; PKCE public client | **Yes** | `identity-stack.ts:152` (`webOrigins(STUDIO_ORIGIN, PORTAL_ORIGIN).map(o => \`${o}/\`)`); client `generateSecret: false` (existing); app redirect default `${window.location.origin}/`; callback path documented in §2 TB3. One stale placeholder remains (TM-2, advisory). |
| Release builds both apps | **Yes** | `scripts/release.mjs:180-187`. |
| Region confinement, cdk-nag clean | **Yes** | `npx cdk synth Galaxy-dev-WebHosting --quiet` exits 0 with no cdk-nag error; synthesized template contains only us-east-2 resources except the WAF API ARNs in IAM; the custom resource Lambda/provider are us-east-2. |
| Contracts, events, tables, agents, simulators unchanged | **Yes** | No contract/asyncapi/agent/service/simulator file in the hosting commits except the hosting UI config, `deps.py` (S3 config only) and stack wiring. |

---

## 4. Owner focus areas

### 4.1 Web ACL custom resource in us-east-1 (least privilege, adopt/update/delete)

- **Scope/region:** `handler.py:21-22` pins `SCOPE="CLOUDFRONT"`, `REGION="us-east-1"`; the client is created in us-east-1 (`handler.py:69-73`, test 164-180). No CloudFormation resource in us-east-1; the stack itself is us-east-2 (`bin/galaxy.ts:996-1014`). Nothing else is created in us-east-1 (no logs configuration).
- **IAM:** synthesized role policy is exactly the three statements above; `ListWebACLs` on `*` only because WAF has no resource-level permission for it; delete/tag restricted to the named ACL; no wildcard `*` resource on any write. The tests assert the absence of `*`/`managedruleset` on delete/tag (lines 200-239). Acknowledged `AwsSolutions-IAM5` with the reason (`web-hosting-stack.ts:135-138`).
- **Create/adopt/update:** `_apply` (`handler.py:88-104`) lists ACLs (paged, `_find` 76-85), updates an existing ACL with the same name, or creates one; create and update converge on the same `RULES`, so a retried create or a property change (content hash, `web-hosting-stack.ts:122`) cannot leave a second ACL or drop rules. Tags are sent only on create (update does not clear them). On update the ACL's existing ARN is returned so the physical id is stable. Tests 83-93, 183-227.
- **Delete:** guarded by ARN equality — an ACL with the same name but a different ARN is left alone (`handler.py:109-111`, test 230-235); absent ACL is a no-op (test 238-242); `WAFAssociatedItemException`/`WAFOptimisticLockException` retried 8×30 s (`handler.py:107-125`), and the function timeout (300 s) and provider timeout (900 s) leave room for the retries (synthesized template). Re-raised after the last attempt (test 104-108).
- **Residual:** adopt-by-name in the same account is by design (a same-account `galaxy-dev-web` ACL would be overwritten); delete can still fail while CloudFront holds the ACL (documented, threat-model §7 item 8). The managed-rule-set ARN in the role policy uses the account id (`:203407759531`) rather than `:aws:`; the deployed stack created and attached the ACL with this exact policy (`deploy-report.md`), so the grant is sufficient in practice — re-verify on the next release if WAF tightens authorization (SEC-2, advisory).

### 4.2 Response security headers and CSP

- Synthesized `ResponseHeadersPolicy` for each app (from `web-hosting-stack.ts:177-199`): `default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self' <sign-in host> [<documents host> portal only]; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`.
- `Override: true` on every header behaviour (CSP, nosniff, X-Frame-Options DENY, Referrer-Policy no-referrer, HSTS `max-age=31536000`). No wildcard in any directive; no `unsafe-eval`, no `unsafe-inline` in `script-src`. `style-src 'unsafe-inline'` is the documented residual for UI inline styles (threat-model §7 item 6). `frame-ancestors 'none'` + `X-Frame-Options: DENY` (defence in depth). `connect-src` for portal is exactly three origins (tested 317-331). Studio `connect-src` has no documents host.
- **CSP compatibility:** the only docs reachable from the browser are the virtual-hosted documents host (portal `connect-src`), the Cognito sign-in host (portal + studio), and `'self'`; no AppSync `wss` is allowed yet (row 8d accepted). `script-src 'self'` covers `/runtime-config.js` and the hashed `/assets/*`.
- **Advisory TM-3 (unchanged):** API cache behaviors carry no `responseHeadersPolicy`, so API 401/403/404 responses through the app origin lack HSTS/nosniff/Referrer-Policy; static responses carry them and HSTS is host-scoped once set. Non-blocking.

### 4.3 `runtime-config.js` holds no secret

- Synthesized content (both apps): `VITE_COGNITO_DOMAIN` (public hosted-UI domain), `VITE_COGNITO_CLIENT_ID` (imported from Identity, a public PKCE client with no secret — `identity-stack.ts:147`), `VITE_PRODUCT_ORDERING_API_BASE_URL: "/"`. No token, password, key, ARN, or client secret.
- Served from the private app bucket via OAC only, `cache-control: no-cache`, invalidated on release (`web-hosting-stack.ts:250-258`); synthesized `SystemMetadata` and `DistributionPaths` confirmed. It is written by CDK `toJsonString` from trusted props (no template evaluation of untrusted input).
- Template test 350-361 asserts the exact three keys and that the serialized object does not match `secret|password|api[_-]?key|token`. App test `runtimeConfig.test.ts` (both apps) asserts the runtime config overrides build env and the redirect returns to `${window.location.origin}/` — both pass locally.
- Secret scan of the hosting files (`git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` on the stack, origins, firewall, app auth configs, `index.html`, `runtime-config.js`, `release.mjs`, `smoke-test.mjs`, `deps.py`) returned no matches.

### 4.4 API calls through CloudFront: uncached, Authorization and Idempotency-Key forwarded

- Every API behavior in the synthesized template has `CachePolicyId 4135ea2d-…` (`CACHING_DISABLED`), `OriginRequestPolicyId b689b0a8-…` (`ALL_VIEWER_EXCEPT_HOST_HEADER`), `ViewerProtocolPolicy: https-only`, all methods, HTTPS-only origin with TLS 1.2, and no viewer function association. Path patterns are limited to each app's declared API prefixes (`web-hosting-stack.ts:28-35,76,81`), tested 162-175.
- No `CustomErrorResponses`; error bodies from the API Gateway reach the browser unmodified.
- The smoke test (`smoke-test.mjs:802-842`) checks the unauthenticated API call returns 401 through the distribution, the app page carries `frame-ancestors 'none'`, the script and config load, and the origin constant matches. The live re-run is part of the release stage (pending, not a defect here).

### 4.5 S3 access only through CloudFront (OAC, BPA, bucket policy)

- Two app buckets: `blockPublicAccess: BLOCK_ALL`, `encryption: S3_MANAGED`, `enforceSSL: true`, no `website` hosting, no CORS. Synthesized: BPA four flags true, SSE-S3, bucket policy with a TLS-deny `s3:*` for `AWS:*` and an allow for `s3:GetObject` to `cloudfront.amazonaws.com` conditioned with `StringEquals` on `AWS:SourceArn = arn:…:cloudfront::<account>:distribution/<own distribution>`. No `ListBucket`.
- Origin uses `S3BucketOrigin.withOriginAccessControl`; synthesized OAC `SigningBehavior: always`, `SigningProtocol: sigv4`, `OriginAccessControlOriginType: s3`; origin `S3OriginConfig` present (test 363-419). The default behavior serves through OAC; the viewer function rewrites only non-`/assets/`, non-`/runtime-config.js` URIs to the literal `/index.html` (no input used in the output other than the prefix check).
- **Residual:** the CDK `BucketDeployment` internal Lambda role (shared custom-resource role) has write access to both app buckets and `cloudfront:CreateInvalidation` on `*`; it is a CDK internal, acknowledged in `web-hosting-stack.ts:88-92` (threat-model T-E3). Not introduced by Galaxy code.

### 4.6 Sign-in callback addresses and portal documents CORS/CSP alignment

- `identity-stack.ts:152`: `callbackUrls: [DEMO_CALLBACK_URL, ...webOrigins(STUDIO_ORIGIN, PORTAL_ORIGIN).map(o => \`${o}/\`)]` — the two hosted origins with trailing slash plus the legacy demo placeholder. The app default redirect URI `${window.location.origin}/` matches the registered value exactly. `webOrigins` filters `null`, and both constants are non-null (`web-origins.ts:10-12`).
- Documents bucket CORS (`project-management-stack.ts:743-748`, synthesized and tested 333-348): one rule, `AllowedOrigins: [https://d1c89ifg7dyng9.cloudfront.net]` (portal origin only), `AllowedMethods: [GET, PUT]`, `AllowedHeaders: ['*']`, `MaxAge: 3600`. `AllowedHeaders: '*'` is broad but needed for the presigned request headers and the bucket is private (TM-4 note, advisory).
- CSP `connect-src` allows exactly the virtual-hosted documents host and the sign-in host; the bucket accepts only the portal origin; the two are derived from the same stack region and bucket name (`web-hosting-stack.ts:61-62`, `project-management-stack.ts:268`).
- **Advisory TM-2 (unchanged):** the unused `DEMO_CALLBACK_URL` (`https://galaxy-dev.example.com/oauth2/idpresponse`) remains in the allowed callback list (`identity-stack.ts:44,152`); `example.com` is IANA-reserved and PKCE still needs the verifier, so it is not exploitable today, but it is a stale entry in a security-relevant allow-list.
- **Advisory TM-5 (unchanged):** the addresses are compile-time constants copied into Cognito callbacks, bucket CORS and the portal CSP; a recreated distribution leaves the old values until the constants are edited and released. The runbook (§4a, `docs/runbooks/deploy-dev.md:2940-2944`) now instructs removing the old address from both; the smoke test fails loudly with the expected value.

### 4.7 TM-1 fix: presigned upload host equals the portal-allowed host

- **Code:** `services/project-management/src/project_management/deps.py:165-191` `get_s3()` builds boto3 with `region_name=region`, `endpoint_url=f"https://s3.{region}.amazonaws.com"` and `config=Config(s3={"addressing_style": "virtual"})` (line 189). No other file changed on the branch in `services/project-management` except `tests/test_deps.py`.
- **Independent reproduction (lockfile boto3, dummy credentials, local signing):**
  - default client (no pinned style): `https://s3.us-east-2.amazonaws.com/galaxy-dev-project-management-documents/...` (path-style — blocked by the portal CSP before the browser sends it);
  - pinned virtual style (`get_s3()`): `https://galaxy-dev-project-management-documents.s3.us-east-2.amazonaws.com/...` — equals the portal `connect-src` host (`web-hosting-stack.ts:62`, deployed bucket name `DOCUMENTS_BUCKET = galaxy-dev-project-management-documents`, `project-management-stack.ts:268` / `bin/galaxy.ts`), and the bucket's CORS origin is the portal origin.
- **CSP:** unchanged and exact; no wildcard was added to fix it (template test 317-331 positively asserts the exact host and negatively asserts `*.amazonaws.com` and the path-style host). The mechanism chosen is the preferred option (a) from the threat model.
- **Regression tests:** `services/project-management/tests/test_deps.py:88-115` (PUT host and path) and `:141-210` (every presign through the seam — upload PUT, document GET, report export GET — and host tracking the configured region) pass (6 passed). The assertion is red under the old default addressing (reproduced above) and green with the pinned virtual style.
- **Live hosted browser upload:** not exercised in this session (no live browser/AWS from a review session) — pending the release-stage check recorded in runbook §4a. Recorded as pending, not a defect.
- **Design alignment:** `design.md:58-62` states the exact three `connect-src` destinations, the pinned virtual-hosted addressing and the test hooks; matches the code and tests.

---

## 5. Common security checks

| Check | Result | Evidence |
|---|---|---|
| SSRF on user-influenced URL | **N/A — no surface.** Edge forwards only to fixed API Gateway hostnames from CDK tokens; no registry URL, connector or simulator in this change. | `web-hosting-stack.ts:212-221`; synthesized origin domains are `Fn::Select`/`Fn::Split` over stack exports. |
| Callback spoofing / replay | **N/A for inbound webhooks; OAuth boundary covered.** No webhook endpoint added; the OAuth code callback uses PKCE S256 + state check + exact callback URL; demo placeholder is unused (TM-2). | `cognito.ts:36-64,135-149`; `AuthProvider.tsx:127-157`; `identity-stack.ts:152`. |
| IDOR / tenant isolation | **Covered, unchanged.** No user data cached or served at the edge; `Authorization` forwarded; Cedar enforcement stays handler-side; uncached API behaviors. | Synthesized cache policy; smoke 401 check; no API code changed. |
| Injection (SQL, command, template, prompt) | **Covered — no new input sink.** Viewer function rewrites to the literal `/index.html` or passes through unchanged; runtime config generated by CDK `toJsonString`; no SQL, shell, template or expression evaluation at the edge; no agent. | `web-hosting-stack.ts:203-209,71`; synthesized function code. |
| Secrets in logs, events or persisted state | **Covered.** No new secret; runtime config has public identifiers only; no new log statement in the handler except the association retry line; no durable execution/event/queue; tokens in memory; `sessionStorage` only for PKCE verifier/state. | `handler.py:124`; `web-hosting-stack.ts:64-71`; `cognito.ts:4-7,135-149`; secret scan no matches. |
| Mass assignment (TMF PATCH) | **N/A — no API contract or handler changed.** | `proposal.md`; diff scope. |
| Unsafe deserialization | **N/A — no deserialization of untrusted input added.** Handler reads CloudFormation `ResourceProperties` (strings/dict) and passes them to WAF API calls; tags dict is stringified per key/value. | `handler.py:128-138`. |
| Replay safety of retried messages / idempotency | **N/A for queues (none added).** `Idempotency-Key` forwarded unchanged through the edge; create/update of the ACL converges (adopt by name), delete guarded by ARN. | `web-hosting-stack.ts:219`; `handler.py:88-111`. |
| Dependencies | **npm audit clean; new Lambda clean; one pre-existing workspace CVE.** `npm audit --omit=dev` root → 0 vulnerabilities. `pip-audit` of the web-firewall Lambda env → no known vulnerabilities (local package skipped). `pip-audit` of the project-management env → 1 known vulnerability in **pillow 13.0.0** (`CVE-2026-137940`, via `fpdf2`, no fix version listed), pre-existing in the workspace lock and not touched by this change. | Commands in §9; `uv.lock:1973`. |
| Frontend token storage / HTML injection | **Covered.** Tokens in module memory only; `sessionStorage` only PKCE verifier/state; no `localStorage` token writes; no `dangerouslySetInnerHTML`; no `eval`/`new Function`. | Grep of `apps/**`; `cognito.ts:4-7,135-149`; `AuthProvider.tsx`. |
| AI features (tool allowlists, confirmation, untrusted content) | **N/A — no agents or MCP tools in this change.** No app uses `dangerouslySetInnerHTML`; no agent reads hosted content. | Grep of `apps/**`; diff scope. |
| Region confinement (§7) | **Covered.** All CDK resources are us-east-2; only the WAF API call targets us-east-1 (CloudFront-scoped ACL); no CloudFormation in us-east-1; no WAF logs created. | Synthesized template; `handler.py:21-22`; `bin/galaxy.ts:996-1014`. |
| Least-privilege IAM | **Covered** for the new firewall role and bucket policies; CDK internal deployment role acknowledged. | Synthesized IAM/bucket policies; `web-hosting-stack.ts:97-144,262-277`. |
| cdk-nag | **Clean.** `cdk synth Galaxy-dev-WebHosting --quiet` exit 0, no cdk-nag error; acknowledgements read with written reasons. | §9. |

---

## 6. Findings

| ID | Severity | Status | Location | Finding | Owner |
|---|---|---|---|---|---|
| **TM-1** | major (resolved) | **Verified fixed** (threat-model cycle 2 + this review) | `services/project-management/src/project_management/deps.py:185-190` (line 189); `infra/lib/web-hosting-stack.ts:62,188`; `services/project-management/tests/test_deps.py:88-115,141-210` | Browser CSP blocked the portal's own presigned upload because the default addressing produced path-style URLs. Fixed by pinning virtual-hosted addressing; presigned host now equals the portal `connect-src` host; regression tests red→green; no CSP wildcard added. Live hosted upload remains a release-time check (runbook §4a). | technical-designer (decision) / backend-developer (code) — **fixed** |
| **TM-2** | minor (advisory) | Carried, non-blocking | `infra/lib/identity-stack.ts:44,152` | `DEMO_CALLBACK_URL = 'https://galaxy-dev.example.com/oauth2/idpresponse'` remains in the allowed callback list; not exploitable today (IANA-reserved host, PKCE verifier still required), but stale. | devops-engineer |
| **TM-3** | minor (advisory) | Carried, non-blocking | `infra/lib/web-hosting-stack.ts:212-221` | API cache behaviors have no response-headers policy → API 401/403/404 responses through the app origin lack HSTS/nosniff/Referrer-Policy. Host-scoped HSTS from the static responses limits impact. | devops-engineer |
| **TM-4** | minor (advisory) | Carried, non-blocking | `infra/lambda/web-firewall/src/galaxy_web_firewall/handler.py:88-104`; `infra/lib/project-management-stack.ts:743-748` | No WAF log destination (metrics + sampled requests only; documented cost trade-off); documents-bucket CORS `AllowedHeaders: ['*']`. | devops-engineer |
| **TM-5** | minor (informational) | Carried, non-blocking; runbook step added | `infra/lib/web-origins.ts:10-12`; `docs/runbooks/deploy-dev.md:2940-2944` | Distribution addresses are compile-time constants copied into Cognito callbacks, bucket CORS and CSP; a distribution recreate leaves the old value until the constants are edited and released. Smoke test fails loudly; runbook now says to confirm the old address is gone from both. | devops-engineer |
| **TM-6** | minor (advisory) | **Resolved on this branch** | `infra/test/web-hosting-stack.test.ts:197,327-330` | The no-wildcard / no-path-style negative assertions named in `design.md:62` are present and pass (`not.toMatch(/\*\.amazonaws\.com/)`, `not.toContain('https://s3.us-east-2.amazonaws.com')`). | devops-engineer — **resolved** |
| **SEC-1** | minor (advisory, pre-existing) | Open advisory (not this change) | `uv.lock:1973` | `pip-audit` on the project-management workspace environment reports **pillow 13.0.0** (`CVE-2026-137940`, no fix version listed) drawn in by `fpdf2` (report PDF export). No Python dependency was added or changed by add-web-hosting; `npm audit --omit=dev` is clean and the web-firewall Lambda audit is clean. Track separately from this change; no severity data was published by the advisory database and no fix is available. | backend-developer |
| **SEC-2** | minor (advisory / verification note) | Verified in practice | `infra/lib/web-hosting-stack.ts:98` | The firewall role grants `wafv2:CreateWebACL`/`UpdateWebACL` on managed-rule-set ARNs built with the account id rather than `:aws:`. The deployed stack created and attached the ACL with this exact policy (`factory/deploy-report.md`), so it is sufficient in practice; if WAF authorization changes on a future release, reconcile the ARN with `aws wafv2 list-managed-rule-groups --scope CLOUDFRONT`. Not a blocking finding. | devops-engineer |
| **SEC-3** | nit (advisory) | Open advisory (docs) | `docs/demo/add-web-hosting.md:38-39`; `CHANGELOG.md:105-109` | The demo notes and changelog say "no independent code or security review is on record yet"; this review (and the parallel code review) now satisfies §8.7, so the statement is stale. Update at archive. | tech-writer |

**No blocker or major finding. No change requested.**

### Build handoff claims checked

- **TM-1 TDD entry:** `services/project-management/tests/test_deps.py` contains the
  regression test asserting the presigned PUT host equals
  `https://galaxy-dev-project-management-documents.s3.us-east-2.amazonaws.com`
  and path `/documents/staging/project/upload-1.pdf` (lines 88-115); extended
  by the branch tests for all presigns through the seam (141-210). Red-under-old
  code confirmed by local reproduction (path-style host without the pinned
  config) and green with the fix (6 passed).
- **Root cause line:** `services/project-management/src/project_management/deps.py:189`
  is `config=Config(s3={"addressing_style": "virtual"}),` inside `get_s3()` —
  matches the claimed location.
- **No TDD exemptions:** none were granted; confirmed no exemption record exists.
- **Earlier implementation has no factory build handoff:** the hosting commits
  are outside the factory; `factory/test-report.md` maps all 12 spec scenarios
  with passing local tests and marks the live checks pending release. Verified
  the 12 scenario rows correspond to real test names that pass in this session.
- **Accepted out-of-scope:** row 8d live updates not configured (apps poll 30 s)
  — confirmed in `apps/*/src/lib/auth/config.ts` (no `VITE_APPSYNC_EVENTS_URL`
  in runtime config) and deploy report; not a defect.
- **TM-2..TM-6 advisory:** carried as advisory; TM-6 resolved by branch tests;
  no new evidence makes any of them a blocker or major.

---

## 7. Residual risks accepted for this change

1. Direct API Gateway endpoints bypass the web firewall (ADR-0048:36); Cognito
   JWT, Cedar and API Gateway throttling remain the controls.
2. WAF rate limit is per client IP (2,000/5 min): shared NATs can be throttled
   and distributed clients can evade; authentication is the primary control.
3. WAF Common Rule Set false positives can block a valid TMF request; only
   `SizeRestrictions_BODY` is overridden to Count; sampled requests (3-day
   window) show the blocking rule; no WAF log destination (TM-4).
4. Viewer TLS policy fixed by the default `cloudfront.net` certificate (origins
   are TLS ≥ 1.2); HSTS is max-age only without `includeSubDomains`/`preload`
   because the host is under the shared `cloudfront.net` registrable domain.
5. `style-src 'unsafe-inline'` is allowed for UI inline styles; script
   execution stays `script-src 'self'`.
6. Stale distribution address constants on a recreate (TM-5); runbook step added.
7. WAF ACL delete can fail while CloudFront still holds the ACL; bounded retry
   and re-run documented.
8. CDK internal `BucketDeployment` role is shared and broader than one stack
   (acknowledged, `web-hosting-stack.ts:88-92`).
9. Row 8d will need `wss://…` added to `connect-src` before the live channel is
   enabled; not present today by design.
10. Live hosted document upload and the post-release smoke check are pending the
    release stage; the TM-1 fix is committed and green locally but not yet
    released to dev.

---

## 8. Verification evidence (this review, run `d47d749f-8df7-426f-8b9c-6c0073a21333`)

All commands were run from the checkout root (or with the tool pointed at a
folder), each as its own command, in `add-web-hosting` at HEAD `69776468`.

| Check | Command / inspection | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-web-hosting` | **PASS** — `18d438249ab6c6d520951c6f3a63bd9eecf8c7e07c270f2036aafbc21057d41c` (matches assignment) |
| Evidence digest after review | same command after the review | **PASS** — same digest (implementation unchanged) |
| Web hosting template + scenario tests | `npm --prefix infra test -- web-hosting-stack.test.ts --runInBand` | **PASS** — 22 passed, 0 failed |
| Web firewall handler tests | `uv run --directory infra/lambda/web-firewall pytest tests -q` | **PASS** — 12 passed |
| Dependency seam tests (TM-1) | `uv run --directory services/project-management pytest tests/test_deps.py -q` | **PASS** — 6 passed |
| Project-management full suite | `uv run --directory services/project-management pytest tests -q` | **PASS** — 1203 passed, 275 pre-existing Powertools warnings |
| App runtime-config tests | `npm --prefix apps/studio test -- --run src/test/runtimeConfig.test.ts` and `npm --prefix apps/project-portal test -- --run src/test/runtimeConfig.test.ts` | **PASS** — 1 passed each |
| OpenSpec validation | `npx openspec validate add-web-hosting --strict` | **PASS** — valid |
| CDK synth + cdk-nag | `npm --prefix infra run synth -- Galaxy-dev-WebHosting --quiet` | **PASS** — exit 0, no cdk-nag error (placeholder "not built" notices only for the unbuilt apps) |
| Synthesized template inspection | `node` reading `infra/cdk.out/Galaxy-dev-WebHosting.template.json`: responses/cache/origin policies, CSP, IAM statements, buckets, OAC, bucket policies, deployments, Lambda timeouts, custom resource | **PASS** — as recorded in §2–§4: `4135ea2d…` = `CACHING_DISABLED`, `b689b0a8…` = `ALL_VIEWER_EXCEPT_HOST_HEADER`, no `CustomErrorResponses`, `WebACLId` on both distributions, no WAF CloudFormation resource/us-east-1 resource, IAM = named ACL + managed rule sets, buckets BPA/SSE-S3/no website/no CORS, OAC `always`/`sigv4`, bucket policy TLS-deny + `GetObject` to `cloudfront.amazonaws.com` with `AWS:SourceArn`, portal CSP exact host list with no wildcard, runtime config exactly three public values, firewall function 300 s / provider 900 s |
| TM-1 presign reproduction | `uv run --directory services/project-management python -c …` (dummy credentials, local signing, lockfile boto3): default client vs `Config(s3={'addressing_style':'virtual'})` | **PASS** — default `https://s3.us-east-2.amazonaws.com/galaxy-dev-project-management-documents/...` (path-style); pinned `https://galaxy-dev-project-management-documents.s3.us-east-2.amazonaws.com/...` (portal-allowed host) |
| Secret scan | `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]" -- infra/lib/web-hosting-stack.ts infra/lib/web-origins.ts infra/lambda/web-firewall apps/studio/src/lib/auth/config.ts apps/project-portal/src/lib/auth/config.ts apps/studio/index.html apps/project-portal/index.html apps/studio/public/runtime-config.js apps/project-portal/public/runtime-config.js scripts/release.mjs scripts/smoke-test.mjs services/project-management/src/project_management/deps.py` | **PASS** — no matches |
| Frontend storage/HTML-injection scan | `git grep -n "dangerouslySetInnerHTML\|localStorage\|sessionStorage\|eval(\|new Function" -- apps/studio/src apps/project-portal/src` | **PASS** — only comments/tests for no-`dangerouslySetInnerHTML`/no-token-storage; `sessionStorage` only for PKCE verifier/state, removed on use; no `eval`/`new Function` |
| npm production audit | `npm audit --omit=dev` (root lockfile) | **PASS** — 0 vulnerabilities |
| Python audit (new Lambda) | `uv run --directory infra/lambda/web-firewall --with pip-audit pip-audit` | **PASS** — no known vulnerabilities (local package skipped) |
| Python audit (project-management env) | `uv run --directory services/project-management --with pip-audit pip-audit` | **FAIL (pre-existing, outside this change)** — 1 known vulnerability: `pillow 13.0.0` `CVE-2026-137940` (via `fpdf2`, no fix version); recorded as SEC-1 advisory |
| Board inbox | `node .factory/node_modules/software-factory/bin/software-factory.mjs board threads --open --to security-reviewer --change add-web-hosting --run d47d749f-8df7-426f-8b9c-6c0073a21333` | **PASS** — no open threads addressed to security-reviewer |
| Live smoke / hosted document upload / live AWS checks | not run from this review session (no live browser or AWS calls; the hosting stack was deployed on 2026-12-29 per `factory/deploy-report.md`; the TM-1 fix is not yet released) | **SKIP** — release-stage verification item (runbook §4a) |
| Full Playwright e2e | not run (requires deployed dev environment and credentials; live-gated) | **SKIP** — live-gated by design |

---

## 9. Verdict

**PASS.** The single major finding from the threat model, **TM-1** (browser CSP
blocked the portal's own presigned document upload), is fixed and verified in the
code, the regression tests and an independent local reproduction: `get_s3()` pins
virtual-hosted S3 addressing, so the presigned PUT/GET host is exactly the
virtual-hosted documents-bucket host the portal's exact `connect-src` allows and
the bucket's `PORTAL_ORIGIN` CORS accepts. No CSP wildcard was added.

The edge is transparent to authentication and authorization: API behaviors are
uncached, forward `Authorization` and `Idempotency-Key` (all headers except
`Host`), preserve API error bodies, and keep HTTPS-only origins. Both app buckets
are private with BPA, SSE-S3, OAC and a source-ARN-conditioned `GetObject` policy.
The us-east-1 web ACL is created only through the WAF API by a tightly scoped
custom resource whose create/update converge by name and whose delete is
ARN-guarded. The runtime config holds exactly three public identifiers and no
secret. Sign-in returns to the app's own address with PKCE + state and exact
callback URLs. cdk-nag is clean, the template/scenario tests (22), firewall
tests (12), dependency seam tests (6), full project-management suite (1203) and
app runtime-config tests pass, and `npm audit`/the web-firewall Python audit are
clean.

Remaining items are **advisory only** (TM-2…TM-5 carried as non-blocking, TM-6
resolved by the branch tests, SEC-1 pre-existing pillow CVE outside this
change, SEC-2 managed-rule-set ARN verified in practice, SEC-3 stale docs
status), plus the accepted trade-offs in §7. The live hosted document upload
and post-release smoke re-run remain release-stage verification items (runbook
§4a), not defects of this change.

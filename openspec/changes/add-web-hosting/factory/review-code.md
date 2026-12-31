# Code review: add-web-hosting

**Verdict:** **PASS** (advisory minors only — no blocker or major)
**Stage:** review-code · **Reviewer:** code-reviewer
**Change:** `add-web-hosting` · **Run:** `05dc08b6-084a-40a1-b19f-354cd0b6ed2b`, attempt 1
**Implementation digest:** `18d438249ab6c6d520951c6f3a63bd9eecf8c7e07c270f2036aafbc21057d41c` (computed before review and after writing this report; unchanged during review)
**Test run echoed:** `61f220a2-ef61-4f9b-b0fe-f15a88d0eac5:1`
**Date:** 2026-12-30

## Summary

The change hosts Galaxy Studio and the Project Portal on two CloudFront
distributions in front of private S3 buckets, forwards each app's TMF paths on
the same origin (uncached, headers forwarded), serves the apps' public sign-in
settings from a generated `/runtime-config.js`, puts both distributions behind
one `CLOUDFRONT`-scope web ACL in `us-east-1` managed through the WAF API by a
`us-east-2` custom resource, registers the two app origins as Cognito callback
URLs, and aligns the portal's documents upload with the portal CSP and bucket
CORS. The TM-1 fix (virtual-hosted S3 addressing in the project-management seam)
was reviewed and independently reproduced.

Reviewed both the already-merged implementation commits (`4ba9e31b` hosting
infra + apps, `e9c5b3fc` docs, `9f9d90ac` deploy report/archive) and the branch
changes since `main` (`services/project-management/src/project_management/deps.py`
and `tests/test_deps.py` TM-1 fix `2549e9a9`, `openspec/changes/add-web-hosting/design.md`
update, tests, runbook, demo notes, changelog and factory records).

Every spec requirement (5 studio scenarios, 7 project-portal scenarios) is
implemented as designed and traceable to a passing automated test; the only
unrecorded items are the live checks that necessarily wait for the release that
carries the TM-1 fix (advisory CR-8). The design's explicit non-goals (custom
domain, live socket, API stack CORS changes) are respected; nothing is missing,
invented or built the wrong way.

Contracts, data model, events, agents, simulators, Durable Functions and DSQL
are untouched; no generated client/model was edited; the HTTP/TMF error bodies
pass through unchanged because the distributions have no `CustomErrorResponses`.

All 11 open findings are **minor/nit and advisory**; none requires a code fix
before PASS. Owners and refs are listed below. Each was posted as a
non-actionable board message.

## Findings (all advisory — no blocker or major)

| ID | Severity | File:line | Problem | Why it matters | Suggested fix | Owner |
|---|---|---|---|---|---|---|
| CR-1 | minor (advisory) | `infra/lib/web-hosting-stack.ts:212-221` | API cache behaviors carry no `responseHeadersPolicy`. | API 401/403/404 responses through the app origin lack `Strict-Transport-Security` and `X-Content-Type-Options: nosniff`; the static responses carry them and HSTS is host-scoped once set, so exposure is small (threat-model TM-3). | Attach a second response-headers policy with HSTS (same max-age) + `X-Content-Type-Options` + `Referrer-Policy` to the API behaviors, or record the decision as accepted; add a template assertion. | devops-engineer |
| CR-2 | minor (advisory) | `infra/lambda/web-firewall/src/galaxy_web_firewall/handler.py:88-104` | `_apply` adds tags only on create; the update path (`update_web_acl`) and the adopt-an-existing-ACL path never call `TagResource`. | An adopted `galaxy-dev-web` ACL can lack the required `project=galaxy`, `env=dev`, `component=web-hosting` tags (AGENTS.md §7), and a change to the `Tags` custom-resource property never reaches AWS. | After `create`/`update`, call `tag_resource` with the sorted tags for the ACL ARN (and cover the adopt/update case in `test_handler.py`). | devops-engineer |
| CR-3 | minor (advisory) | `infra/lambda/web-firewall/src/galaxy_web_firewall/handler.py:17,124` | Standard-library `logging` is used with no configuration; the root logger defaults to WARNING, so the `logger.info` retry line is never emitted. | The delete-retry/association diagnostic is invisible in CloudWatch, and AGENTS.md §8.5 asks for the Powertools logger (structured JSON, correlation) rather than `print`/unconfigured stdlib logging. | Configure logging (or switch to Powertools logger + env); one structured line for create/adopt/update/delete-retry. | devops-engineer |
| CR-4 | minor (advisory) | `infra/lib/web-hosting-stack.ts:98,108-111` | The managed-rule-set grant uses the deployment account id (`arn:${partition}:wafv2:us-east-1:${this.account}:global/managedruleset/*/*`) while AWS-managed rule group ARNs use the `aws` pseudo-account. | The deployed ACL created and attached successfully, so the grant is either unnecessary or does not match what it names; the policy is not quite what the comment says (threat-model T-E4 / §8 item 6). | Confirm with `aws wafv2 list-managed-rule-groups --scope CLOUDFRONT --region us-east-1` and IAM policy simulation; correct the ARN (or drop the unneeded grant) and update the template test. | devops-engineer |
| CR-5 | minor (advisory) | `infra/lib/identity-stack.ts:44,152` | `DEMO_CALLBACK_URL = 'https://galaxy-dev.example.com/oauth2/idpresponse'` remains one of the allowed PKCE callback URLs. | Stale, unused allowed redirect in a security-relevant allow-list (threat-model TM-2). Not exploitable today (`example.com` is IANA-reserved; PKCE verifier still required). | Remove the placeholder or document the exact test that still needs it; keep `callbackUrls` to `${STUDIO_ORIGIN}/` and `${PORTAL_ORIGIN}/`. | devops-engineer |
| CR-6 | minor (advisory) | `infra/lib/web-hosting-stack.ts:270-273`; `handler.py:28-33` | No WAF log destination is configured (CFR3 acknowledged). | After the 3-day sampled-request window there is no trace of a blocked request (false-positive triage, T-R1/T-D2; threat-model TM-4). Cost trade-off acknowledged. | Accept for the showcase; if triage needs it, add a WAF logging configuration in the custom resource with the destination chosen per §7 and record the monthly cost. | devops-engineer |
| CR-7 | minor (advisory) | `infra/lib/web-origins.ts:7-11`; `docs/runbooks/deploy-dev.md:2939-2943` | App origin constants are compile-time values copied into the Cognito callback list, documents-bucket CORS and portal CSP. | Recreating a distribution leaves the old address in all three until the constants are edited and released (threat-model TM-5). Smoke test fails loudly with the expected value. | No code change for this change; the runbook now names confirming the old address is gone from callbacks/CORS/CSP. Keep as accepted residual. | devops-engineer |
| CR-8 | minor (advisory) | `openspec/changes/add-web-hosting/design.md:62`; `factory/deploy-report.md:33-36`; `docs/runbooks/deploy-dev.md` §4a | The design's test hook asks for a hosted-upload check (e2e or recorded manual check in the deploy report); it is not yet recorded, and the live unauthenticated 401-through-distribution check is also pending release. | The TM-1 fix (`2549e9a9`) and the hosting change are not deployed yet, so the two live-only checks cannot be recorded at review time; they are the last unverified spec evidence (threat-model §8 item 3). | Record the §4a manual upload check (expected virtual-hosted PUT host, 200, document listed) and the smoke 401 line in the deploy report after the next release. | devops-engineer |
| CR-9 | minor (advisory) | `openspec/changes/add-web-hosting/specs/studio/spec.md:16-18`; `specs/project-portal/spec.md:16-18` | Spec scenario "Unencrypted requests are redirected" reads on the app address; forwarded API paths use `HTTPS_ONLY` and return 403 rather than redirecting. | Wording/behavior mismatch carried forward as SV-1; the app address does redirect (`redirect-to-https`), the API paths refuse plaintext. | Clarify the scenario wording ("from the app address" / "refused or redirected") or record the 403 as intended. | product-analyst |
| CR-10 | nit (advisory) | `openspec/changes/add-web-hosting/specs/project-portal/spec.md:6,9,24` | "The Project Portal" is capitalized mid-sentence. | Consistency nit carried forward as SV-2. | Normalize capitalization. | product-analyst |
| CR-11 | nit (advisory) | `factory/test-report.md:50-51` | `@vitest/coverage-v8` is not in the repo lockfile, so vitest `--coverage` cannot run for the two app packages (coverage SKIP with a manual line audit). | AGENTS.md §8.7(2) asks for ≥ 80% line coverage on changed packages; the two `apps/*/src/lib/auth/config.ts` files are exercised but not machine-measured. | Add `@vitest/coverage-v8` to the app dev dependencies (or lockfile) in a follow-up and keep the manual audit until then. | test-engineer |

## Owner focus areas — assessed

1. **Web ACL custom resource (`us-east-1`, least privilege, adopt/update/delete).**
   `handler.py:21-22,69-73,128-138` creates a `wafv2` client pinned to `us-east-1` with
   `Scope=CLOUDFRONT` from a `us-east-2` Lambda (no CloudFormation in `us-east-1`;
   verified the stack synthesizes no `AWS::WAFv2::*` resource and the only CDK
   resources are in `us-east-2`). IAM (`web-hosting-stack.ts:97-113`) grants
   `ListWebACLs` on `*`, `CreateWebACL`/`UpdateWebACL` on the named ACL ARN and the
   managed-rule-set ARN, and `DeleteWebACL`/`TagResource` on the named ACL only;
   the template test asserts each action's resource set. `_apply` adopts an
   existing ACL by name and converges on `RULES`; `contentHash` triggers Update;
   `_delete` guards on ARN equality, is a no-op when absent, and retries
   `WAFAssociatedItemException`/`WAFOptimisticLockException` 8×/30 s (210 s of the
   converted 5-minute timeout). Create/update/adopt/delete/delete-guard/tag tests
   all pass. Residuals are CR-2 (tags on update/adopt), CR-3 (logging), CR-4
   (managed-rule-set ARN account).
2. **Security headers / CSP.** Synthesized CSPs verified directly:
   `default-src 'none'`, `script-src 'self'`, `style-src 'self' 'unsafe-inline'`,
   `img-src 'self' data: blob:`, `font-src 'self' data:`,
   `connect-src 'self' <sign-in>` (studio) and `connect-src 'self' <sign-in>
   https://galaxy-dev-project-management-documents.s3.us-east-2.amazonaws.com`
   (portal), `base-uri 'none'`, `form-action 'self'`, `frame-ancestors 'none'`;
   `X-Content-Type-Options`, `X-Frame-Options: DENY`, `Referrer-Policy:
   no-referrer`, HSTS 365 days (max-age only, appropriate for a shared
   `cloudfront.net` registrable domain). No wildcard and no path-style S3 host.
   `style-src 'unsafe-inline'` and the fixed default viewer TLS policy are
   acknowledged residuals. API behaviors lack headers (CR-1 / TM-3).
3. **`/runtime-config.js` holds no secret.** Exactly three values:
   `VITE_COGNITO_DOMAIN`, `VITE_COGNITO_CLIENT_ID` (public PKCE client, no
   secret), `VITE_PRODUCT_ORDERING_API_BASE_URL: '/'`. Written by
   `Source.data` from the trusted props, which overrides the bundled
   `public/runtime-config.js` in the deployment zip (checked the CDK
   BucketDeployment source extraction order; both deployments use the same
   `contents_dir` in order and the test/smoke confirm the generated object).
   Served from the private bucket over OAC with `no-cache` and invalidated on
   release. Secret scan of the changed files returned no matches.
4. **API calls through CloudFront.** Every API behavior uses
   `CachePolicy.CACHING_DISABLED` (no cross-user response mixing),
   `OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER` (forwards `Authorization`,
   `Idempotency-Key` and query strings; origin gets its own `Host`),
   `ALLOW_ALL` methods, `viewerProtocolPolicy: HTTPS_ONLY`, and an
   `HttpOrigin` with `https-only` / `TLSv1.2`; no viewer function on API
   behaviors; no `CustomErrorResponses` on either distribution, so the API's own
   TMF `Error` bodies pass through. Origin domains synthesized correctly
   (`Fn.select(2, Fn.split('/', endpoint))` → `<api-id>.execute-api.us-east-2.amazonaws.com`).
5. **S3 access only through CloudFront.** Two buckets: BPA all four flags, SSE-S3,
   `enforceSSL` (TLS-only deny), OAC `always`/`sigv4`, bucket policy allows
   `s3:GetObject` only to `cloudfront.amazonaws.com` conditioned on
   `AWS:SourceArn` of the owning distribution; no `ListBucket`, no website
   hosting. Template tests assert both buckets, both OACs and both policies.
6. **Sign-in callbacks and portal documents CORS/CSP alignment.** Cognito web
   client `callbackUrls` = stale demo placeholder (CR-5) + `${STUDIO_ORIGIN}/` +
   `${PORTAL_ORIGIN}/`; the apps default `redirectUri` to
   `${window.location.origin}/`, an exact match (and the viewer function
   preserves the query string when rewriting `/` → `/index.html`). Documents
   bucket CORS allows only `PORTAL_ORIGIN`, GET/PUT, max age 3600 (synthesized
   `ProjectManagementStack`). Portal CSP `connect-src` carries the
   virtual-hosted documents host computed from `documentsBucketName`
   (`DOCUMENTS_BUCKET = galaxy-dev-project-management-documents`) and the stack
   region — the same host the seam now presigns.
7. **TM-1 fix.** `services/project-management/src/project_management/deps.py:185-190`
   constructs the S3 client with `region_name=region`,
   `endpoint_url=https://s3.<region>.amazonaws.com` and
   `config=Config(s3={"addressing_style": "virtual"})`. Reproduced independently
   with the lockfile botocore and dummy credentials (local signing, no AWS call):
   the seam returns
   `https://galaxy-dev-project-management-documents.s3.us-east-2.amazonaws.com/project-documents-staging/p/u.pdf`;
   the same client without the pin returns the path-style
   `https://s3.us-east-2.amazonaws.com/galaxy-dev-project-management-documents/...`.
   The regression tests assert the host for the upload PUT, document GET and
   report export GET and that the host tracks the configured region. The
   TDD claim (red under path-style, green after the pin) matches the observable
   behavior; the fix is a minimal two-line change in the seam plus tests, and the
   seam is shared by `documents.py` callers, all of which use the same bucket.

## Spec, design, contracts and standards

- **Studio delta (`specs/studio/spec.md`, 5 scenarios):** public HTTPS address
  (two distributions, `redirect-to-https`), deep-link SPA rewrite
  (viewer-request function only on the default behavior), same-origin API paths
  for orchestration/ordering/catalog/service-catalog with a smoke 401 check,
  PKCE sign-in returning to `${origin}/` (runtime config + callback URL), and
  no foreign script/framing (CSP + XFO). All implemented as designed.
- **Project Portal delta (`specs/project-portal/spec.md`, 7 scenarios):** same
  hosting scenarios plus document transfer: upload allowed from the portal
  (presigned PUT host == CSP `connect-src` host == bucket CORS origin) and
  refused from another site (bucket CORS only `PORTAL_ORIGIN`; other origins
  cannot complete the cross-origin PUT). Live browser upload is the pending
  release check (CR-8).
- **Design (`design.md`):** one distribution per app with API forwarding on the
  same origin; web ACL custom resource in `us-east-2` via the WAF API; runtime
  config from the stack; origin constants in `web-origins.ts` checked by smoke;
  test hooks documented and delivered (TM-1 unit test, CSP template test, manual
  §4a check defined; recording pending release).
- **ADR-0048:** decision and consequences match the code; the standing charge is
  recorded with the owner's approval; direct API calls bypassing the WAF are
  documented. No architecture change outside the ADR.
- **Contracts:** no OpenAPI/AsyncAPI/event/data-model change; the apps call the
  existing published TMF paths; no generated code hand-edited.
- **AGENTS.md §7 region confinement:** all CDK stacks/resources are `us-east-2`;
  the web ACL is `CLOUDFRONT` scope in `us-east-1` created via the WAF API (no
  CloudFormation in `us-east-1`); tags `project`/`env`/`component` are applied
  app-wide and per stack; `cdk-nag` clean on synth of `WebHostingStack`
  (verified with `AwsSolutionsChecks` registered as a plugin, exit 0, no
  findings). Cost: about 8 USD/month for the ACL and three rules, the rest
  scale-to-zero; no always-on compute was added (custom-resource Lambdas and the
  CDK BucketDeployment singleton are invoked only during stack operations).
- **§8.6 security:** no secrets in code/config/runtime config; no new inbound
  callback endpoint; PKCE + `state` unchanged; `Authorization` and
  `Idempotency-Key` forwarded; no tokens in storage; CSP and headers hardened.
  Threat-model cycle 2 is PASS with TM-2…TM-6 advisory; TM-1 resolved and
  verified.
- **Out of scope / accepted:** row 8d live updates are not configured; the apps
  poll every 30 s and the stale banner says so (ADR-0047). No finding.

## Verification performed (fresh in this checkout)

| Check | Command | Result |
|---|---|---|
| Implementation digest | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-web-hosting` (before and after this report) | **PASS** — `18d438249ab6c6d520951c6f3a63bd9eecf8c7e07c270f2036aafbc21057d41c` both times; implementation unchanged during review |
| Hosting template tests + coverage | `npm --prefix infra test -- web-hosting-stack.test.ts --runInBand --coverage --collectCoverageFrom=lib/web-hosting-stack.ts --collectCoverageFrom=lib/web-origins.ts` | **PASS** — 22 passed, 0 failed, 0 skipped; `web-hosting-stack.ts` 100% lines / 98.59% statements / 50% branches, `web-origins.ts` 100% |
| Web firewall handler tests | `PYTHONPATH=infra/lambda/web-firewall/src uv run pytest infra/lambda/web-firewall/tests -q` | **PASS** — 12 passed (rules, region/scope/client, adopt, update, delete guards/no-op, tag sort) |
| Dependency seam tests | `uv run --directory services/project-management pytest tests/test_deps.py -q` | **PASS** — 6 passed (incl. both TM-1 virtual-hosted tests) |
| Project-management full suite | `uv run --directory services/project-management pytest tests -q` | **PASS** — 1203 passed, 0 failed; 275 pre-existing Powertools warnings |
| App suites | `npm --prefix apps/studio test`; `npm --prefix apps/project-portal test`; `src/test/runtimeConfig.test.ts` in each | **PASS** — studio 276 passed (14 files), portal 202 passed (18 files); runtimeConfig tests pass in both |
| OpenSpec validation | `npx openspec validate add-web-hosting --strict` | **PASS** — valid |
| Infra typecheck / lint | `npm --prefix infra run typecheck`; `npm --prefix infra run lint` | **PASS** — clean |
| cdk-nag synth | `npx tsx` script constructing `WebHostingStack` with `AwsSolutionsChecks(app)` as a validation plugin, `app.synth()` | **PASS** — synth exits 0, no cdk-nag finding; stack children include `Custom::CDKBucketDeployment8693BB…` (the acknowledgement loop targets the real shared deployment Lambda id) |
| Synthesized CSP / origins / ACL | same tsx script printing `DistributionConfig` origins, `WebACLId` and both `ResponseHeadersPolicy` CSPs | **PASS** — origins are the API Gateway hosts; `WebACLId = {Fn::GetAtt: [WebFirewall, Arn]}` on both; portal CSP has exactly `'self'`, sign-in, `https://galaxy-dev-project-management-documents.s3.us-east-2.amazonaws.com`; studio CSP has `'self'`, sign-in only; no wildcard, no path-style host |
| TM-1 pre/ post-fix presign reproduction | `uv run --directory services/project-management python -c …` (lockfile boto3, dummy credentials, local signing) | **PASS** — seam = virtual-hosted documents host; same client without `Config(s3={'addressing_style':'virtual'})` = path-style host |
| Secret scan of changed files | `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` over the hosting/stack/config/test files | **PASS** — no matches |
| Live checks (hosted browser upload, live unauthenticated 401 through distribution, live WAF telemetry, Playwright e2e) | not run — no live AWS/browser calls from a review session; fix not deployed | **SKIP** — pending release, tracked as CR-8 and in the test report |
| Dependency audit (`npm audit` / `pip-audit`) | not run in this session | **SKIP** — no new npm dependency in this change; the web-firewall Lambda adds only `boto3` (already in the workspace lock); recorded as a review item |
| Board inbox | `board threads --open --to code-reviewer --change add-web-hosting --run 05dc08b6…`; `board show m-4966` | **PASS** — no open thread addressed to code-reviewer except the test-stage review request m-4966, answered in-thread with this verdict |

## What was done well

- Clean separation of the web ACL concern into a small, tested handler with a
  converging create/update (adopt by name) and an ARN-guarded, bounded delete —
  the exact failure modes of a WAF custom resource are covered by tests.
- The edge is genuinely transparent to authentication and authorization: uncached
  pass-through with `ALL_VIEWER_EXCEPT_HOST_HEADER`, all methods, HTTPS-only
  origins, and no custom error responses, so TMF error bodies and idempotency
  survive; the viewer function is confined to the default behavior.
- Defence in depth on the buckets (BPA, SSE-S3, TLS-only deny, OAC, source-ARN
  bucket policy) and an exact, non-wildcard CSP; the portal documents host is
  derived from the same bucket name and region used by the stack.
- The TM-1 fix is minimal and at the right seam; the regression tests assert the
  exact allowed host for every presign path through `get_s3()`, and the docs
  (design, runbook, demo) explain the host pin and warn against widening the CSP.
- Tests assert observable template/behavior (policy IDs, CSP directives, ARN
  scoping, deploy-time runtime-config contents, real botocore signing) and are
  deterministic (local signing with dummy credentials, no network); the 12 spec
  scenarios trace cleanly to named tests.
- Docs, ADR, runbook, demo notes and changelog were updated with the change, and
  the operational verification debt (live upload, live 401) is stated plainly
  rather than hidden.

## Remaining risk

- The live hosted document upload and the live unauthenticated-401-through-
  distribution check cannot be recorded until the release that carries the TM-1
  fix; the runbook §4a manual check and the smoke checks cover them at the next
  deploy stage (CR-8).
- The advisory items above (API-behavior headers, WAF tags/logging, managed
  rule-set ARN, stale callback, origin constants, spec wording/capitalization,
  vitest coverage tooling) are non-blocking and have owners.

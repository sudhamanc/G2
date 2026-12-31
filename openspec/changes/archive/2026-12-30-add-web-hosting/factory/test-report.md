# Test report: add-web-hosting
Verdict: PASS
Validation receipt: a92e1cf9-c871-4c0c-ac6a-e653ff205447:1
Implementation digest: 18d438249ab6c6d520951c6f3a63bd9eecf8c7e07c270f2036aafbc21057d41c
Run: 2026-12-30T19:46:42Z · 69776468

## Traceability
| Capability | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| studio | Galaxy Studio is served at a public address | A screen opens from its own address | `infra/test/web-hosting-stack.test.ts::an app address serves the app, and files keep their own address`; `infra/test/web-hosting-stack.test.ts::a screen opens from its own address: Studio serves the app bucket through OAC and rewrites deep links` | PASS |
| studio | Galaxy Studio is served at a public address | Data still needs a sign-in | `infra/test/web-hosting-stack.test.ts::data still needs a sign-in: Studio API paths are uncached, keep their methods and forward the caller's headers`; `scripts/smoke-test.mjs` unauthenticated 401 check (pending release, live) | PASS (local) / pending live |
| studio | Galaxy Studio is served at a public address | Unencrypted requests are redirected | `infra/test/web-hosting-stack.test.ts::unencrypted requests to Studio are redirected to the encrypted address` | PASS |
| studio | Galaxy Studio sign-in returns to the hosted app | Sign-in returns to the app | `infra/test/web-hosting-stack.test.ts::sign-in accepts exactly the hosted app addresses`; `infra/test/web-hosting-stack.test.ts::sign-in returns to the app: Studio runtime config carries only public settings and is refreshed on release`; `apps/studio/src/test/runtimeConfig.test.ts::takes its sign-in settings from the hosting stack and returns people to its own address` | PASS |
| studio | Galaxy Studio sign-in returns to the hosted app | Another site cannot embed the app | `infra/test/web-hosting-stack.test.ts::another site cannot embed Studio: framing is denied and scripts come only from the app itself` | PASS |
| project-portal | The Project Portal is served at a public address | A screen opens from its own address | `infra/test/web-hosting-stack.test.ts::an app address serves the app, and files keep their own address`; `infra/test/web-hosting-stack.test.ts::a screen opens from its own address: Portal serves the app bucket through OAC and rewrites deep links` | PASS |
| project-portal | The Project Portal is served at a public address | Data still needs a sign-in | `infra/test/web-hosting-stack.test.ts::data still needs a sign-in: Portal API paths are uncached, keep their methods and forward the caller's headers`; `scripts/smoke-test.mjs` unauthenticated 401 check (pending release, live) | PASS (local) / pending live |
| project-portal | The Project Portal is served at a public address | Unencrypted requests are redirected | `infra/test/web-hosting-stack.test.ts::unencrypted requests to Portal are redirected to the encrypted address` | PASS |
| project-portal | The Project Portal sign-in returns to the hosted app | Sign-in returns to the app | `infra/test/web-hosting-stack.test.ts::sign-in accepts exactly the hosted app addresses`; `infra/test/web-hosting-stack.test.ts::sign-in returns to the app: Portal runtime config carries only public settings and is refreshed on release`; `apps/project-portal/src/test/runtimeConfig.test.ts::takes its sign-in settings from the hosting stack and returns people to its own address` | PASS |
| project-portal | The Project Portal sign-in returns to the hosted app | Another site cannot embed the app | `infra/test/web-hosting-stack.test.ts::another site cannot embed Portal: framing is denied and scripts come only from the app itself` | PASS |
| project-portal | Documents transfer from the hosted portal | Upload is allowed from the portal | `services/project-management/tests/test_deps.py::test_s3_presigned_put_uses_the_portal_allowed_virtual_hosted_host`; `services/project-management/tests/test_deps.py::test_every_presigned_url_through_the_seam_uses_the_portal_allowed_host`; `infra/test/web-hosting-stack.test.ts::upload is allowed from the portal: its connect-src names only its origin, sign-in and the exact documents host` | PASS (local) / live hosted upload pending release |
| project-portal | Documents transfer from the hosted portal | Upload is refused from another site | `infra/test/web-hosting-stack.test.ts::upload is refused from another site: the documents bucket accepts browser requests only from the portal origin`; `infra/test/web-hosting-stack.test.ts::upload is allowed from the portal: its connect-src names only its origin, sign-in and the exact documents host` (no wildcard, no path-style host); `infra/test/web-hosting-stack.test.ts::the content policy allows no foreign script, and only the portal reaches the documents bucket` | PASS |

`tasks.md` has no `## Review focus` section, so there are no extra review-focus rows.

## Suites
| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `npm --prefix infra test -- web-hosting-stack.test.ts --runInBand --coverage --collectCoverageFrom=lib/web-hosting-stack.ts --collectCoverageFrom=lib/web-origins.ts` | 22 | 0 | 0 | 4.0 s |
| `PYTHONPATH=infra/lambda/web-firewall/src uv run pytest infra/lambda/web-firewall/tests -q --cov=galaxy_web_firewall --cov-report=term-missing` | 12 | 0 | 0 | 0.75 s |
| `uv run --directory services/project-management pytest tests -q --cov=project_management.deps --cov-report=term-missing` | 1203 | 0 | 0 | 19.3 s |
| `npm --prefix apps/studio test` (14 files, includes `src/test/runtimeConfig.test.ts`) | 276 | 0 | 0 | 5.9 s |
| `npm --prefix apps/project-portal test` (18 files, includes `src/test/runtimeConfig.test.ts`) | 202 | 0 | 0 | 6.2 s |
| `npx openspec validate add-web-hosting --strict` | valid | — | — | — |
| `npm --prefix infra run typecheck` / `npm --prefix infra run lint` | clean | — | — | — |
| `uv run --directory infra/lambda/web-firewall ruff check tests` + `ruff format --check tests` | clean | — | — | — |
| `uv run --directory services/project-management ruff check tests/test_deps.py` + `ruff format --check tests/test_deps.py` | clean | — | — | — |
| Playwright `tests/e2e` | not run | — | live-gated | — |

Notes:
- The project-management suite grew from 1201 to 1203 tests (the two new `test_deps.py` tests); its 275 Powertools warnings are pre-existing.
- Playwright e2e specs are all gated on a deployed dev environment and credentials (see `playwright.config.ts` and `tests/e2e/*.spec.ts`); they were not run per the assignment (TM-1 fix not yet deployed; dev Lambda concurrency 10; never run live suites during a release stage).

## Coverage
| Package | Lines % | Notes |
|---|---|---|
| `infra/lib/web-hosting-stack.ts` | 100% | jest `--coverage` on 22 tests; 98.59% statements, 50% branches, 100% functions |
| `infra/lib/web-origins.ts` | 100% | jest `--coverage`; 100% statements/branches/functions |
| `infra/lambda/web-firewall/src/galaxy_web_firewall/handler.py` | 100% | pytest-cov: 61/61 statements (via root workspace env; the Lambda's own dev group does not include pytest-cov) |
| `services/project-management/src/project_management/deps.py` | 88% | pytest-cov over the full suite (86 statements, 10 missed: lazy getters for secrets/order/party/dedupe/ssm not exercised by this change) |
| `apps/studio/src/lib/auth/config.ts` | SKIP (manual: 100%) | `vitest --coverage` could not measure: `MISSING DEPENDENCY Cannot find dependency '@vitest/coverage-v8'` (not in the repo lockfile). Manual audit: `appEnv` and every executable line of `readStudioEnv` (both `cognito` null and populated branches) are exercised by `runtimeConfig.test.ts` |
| `apps/project-portal/src/lib/auth/config.ts` | SKIP (manual: 100%) | Same: `@vitest/coverage-v8` is not installed. Manual audit: `appEnv` and every executable line of `readPortalEnv` (both branches) are exercised by `runtimeConfig.test.ts` |

`infra/lib/identity-stack.ts` was not measured separately (only the one-line `callbackUrls` registration changed; it is asserted by the existing web-hosting source test). All changed packages have ≥ 80% measured line coverage or an explicit manual audit where the coverage provider is unavailable.

## TM-1 verification (presigned-upload host fix)
- Reproduced locally with dummy credentials and local signing (no AWS call) using the lockfile `boto3`:
  - default/pre-fix addressing: `https://s3.us-east-2.amazonaws.com/galaxy-dev-project-management-documents/project-documents-staging/p/upload-1.pdf` (path-style — blocked by the portal CSP `connect-src`);
  - `deps.get_s3()` (fixed seam): `https://galaxy-dev-project-management-documents.s3.us-east-2.amazonaws.com/project-documents-staging/p/upload-1.pdf` (virtual-hosted — equals the portal-allowed host).
- `test_s3_presigned_put_uses_the_portal_allowed_virtual_hosted_host` (existing regression test) asserts the PUT host equals `https://galaxy-dev-project-management-documents.s3.us-east-2.amazonaws.com` and path `/documents/staging/project/upload-1.pdf`; the new `test_every_presigned_url_through_the_seam_uses_the_portal_allowed_host` extends the same assertion to the upload PUT, document content GET and report export GET.
- Template portal `connect-src` is exactly `'self'`, `https://galaxy-dev-users.auth.us-east-2.amazoncognito.com`, `https://documents-bucket.s3.us-east-2.amazonaws.com` (test placeholder bucket; deployed value is `galaxy-dev-project-management-documents` from `infra/bin/galaxy.ts:1007` / `project-management-stack.ts:271`); no `*.amazonaws.com` wildcard and no path-style `https://s3.us-east-2.amazonaws.com` anywhere in the response headers policies.
- Bucket CORS (synthesized `ProjectManagementStack`): one rule, `AllowedOrigins: [https://d1c89ifg7dyng9.cloudfront.net]` (portal origin), methods GET/PUT, headers `*`, max age 3600.
- The live hosted browser upload is **pending live verification** at the release stage (the fix is not yet deployed); this is recorded as a pending item, not a failure.

## Operational evidence
No load, baseline latency/throughput or resource-use measurement was possible for this change: the hosted environment is live-only, the TM-1 fix is not deployed, and the assignment prohibits running live dev suites (dev Lambda concurrency 10; release is a later stage). That measurement is an explicit exclusion. The available local/template evidence for the affected paths:

- **Firewall rules (invalid/abusive requests):** 2,000 requests per IP per 5 min `RateBasedStatement` Block, `AWSManagedRulesKnownBadInputsRuleSet` (block), `AWSManagedRulesCommonRuleSet` (block with only `SizeRestrictions_BODY` overridden to Count so 8 KB+ API bodies pass). All three rules enumerate/sampled/metrics on; `test_rules_are_the_designed_rate_limit_and_managed_sets`, `test_create_applies_the_allow_default_and_designed_rules`, `test_large_api_bodies_are_counted_not_blocked`. ACL is `CLOUDFRONT` scope in `us-east-1` (`test_web_acl_lives_in_us_east_1_and_has_cloudfront_scope`, `test_waf_client_is_created_in_us_east_1`); template IAM allows `ListWebACLs` on `*`, Create/Update on the named ACL + managed rule sets, Delete/Tag on the named ACL only.
- **Duplicate/recovery (WAF custom resource):** create adopts an existing ACL by name and converges on the same rules (`test_create_adopts_an_existing_acl_with_the_same_name`); update keeps one ACL (`test_create_then_update_keeps_one_acl`); tags sorted deterministically (`test_create_sorts_tags`); delete leaves an ACL with a different ARN (`test_delete_leaves_an_acl_with_a_different_arn`), is a no-op when absent (`test_delete_of_an_absent_acl_is_a_no_op`), and retries bounded at 8 attempts / 30 s on `WAFAssociatedItemException` then re-raises (`test_delete_waits_for_cloudfront_and_leaves_other_acls`, `test_delete_reports_an_acl_that_stays_in_use`).
- **Unauthorized requests / error-path preservation:** API behaviors use `CACHING_DISABLED` (no cross-user response mixing), `ALL_VIEWER_EXCEPT_HOST_HEADER` (forwards `Authorization`, `Idempotency-Key`, query strings; origin gets its own `Host`), all methods allowed, HTTPS-only origins with TLS ≥ 1.2, and no `CustomErrorResponses` so the API's own 401/403/404 bodies pass through unchanged. Template tests cover both apps; the live unauthenticated 401 check exists in `scripts/smoke-test.mjs` and is pending at release.
- **Static delivery:** default behavior serves the app bucket via OAC, is HTTPS-redirected (`redirect-to-https`), optimized cache with the headers policy and SPA viewer-request rewrite (deep links → `/index.html`, `/assets/*` and `/runtime-config.js` passthrough); API behaviors have no rewrite function. App buckets block all public access, SSE-S3, TLS-only deny policy, `GetObject` only to `cloudfront.amazonaws.com` conditioned on the owning distribution ARN; OAC signing `always`/`sigv4`.
- **Browser policy:** `default-src 'none'`, `script-src 'self'`, `frame-ancestors 'none'`, `base-uri 'none'`, `form-action 'self'`, `X-Frame-Options: DENY`, `X-Content-Type-Options` override, `Referrer-Policy: no-referrer`, HSTS 365 days; portal `connect-src` exact host list as above; studio `connect-src` only `'self'` + sign-in host.
- **Release refresh:** pages deployment writes `/runtime-config.js` with only `VITE_COGNITO_DOMAIN`, `VITE_COGNITO_CLIENT_ID`, `VITE_PRODUCT_ORDERING_API_BASE_URL` (no secret; matches the app `runtimeConfig.test.ts` expectation), `cache-control: no-cache`, and invalidates `/index.html` and `/runtime-config.js`; assets upload before pages with immutable one-year caching.
- **Exclusions / missing evidence:** live load/latency/throughput, live smoke (`scripts/smoke-test.mjs`), hosted browser document upload, `galaxy-pm` browser sign-in, live WAF/CloudFront telemetry. `cdk synth Galaxy-dev-WebHosting` via `npm --prefix infra run synth -- Galaxy-dev-WebHosting` exited 0 with no cdk-nag error (placeholder notice for unbuilt apps only).

## Defects
| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Root-cause hypothesis | Owner |
|---|---|---|---|---|---|---|---|---|
| — | — | — | — | — | — | — | No defects found | — |

Advisories carried forward (non-blocking, not introduced by this test run):
- **SV-1 (minor, product-analyst):** spec wording "Unencrypted requests are redirected" covers the app address; forwarded API paths use `HTTPS_ONLY` and return 403 rather than redirecting. Tests assert `redirect-to-https` on the default behavior and `https-only` on API behaviors.
- **SV-2 (nit, product-analyst):** "The Project Portal" capitalization in the portal delta.
- **TM-2 … TM-5 (minor, devops-engineer):** stale demo callback URL, API behavior headers policy, WAF log destination, stale origin constants after distribution recreate. **TM-6** (no-wildcard negative assertion) is addressed by the new `upload is allowed from the portal…` template test (`not.toMatch(/\*\.amazonaws\.com/)`, `not.toContain('https://s3.us-east-2.amazonaws.com')`).
- **Test tooling gap:** `@vitest/coverage-v8` is not in the repo lockfile, so vitest `--coverage` cannot run for the two app packages (recorded as SKIP above with a manual line audit).

## Changed test files
- `infra/test/web-hosting-stack.test.ts` — 14 new tests (template + cross-stack CORS) and the no-wildcard assertion on the existing content policy test.
- `infra/lambda/web-firewall/tests/test_handler.py` — 8 new tests (rules, region/scope, us-east-1 client, adopt, delete guards, tags).
- `services/project-management/tests/test_deps.py` — 2 new tests (all presigns through the seam virtual-hosted; host tracks region).
- `services/project-management/tests/conftest.py` — unchanged.

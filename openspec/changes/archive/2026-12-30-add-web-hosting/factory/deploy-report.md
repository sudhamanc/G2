# Deploy report — add-web-hosting (dev)

**Stage:** deploy · **Date:** 2026-12-30 (US Eastern) · **Release command:**
`node scripts/release.mjs apply --target=dev` · **Verdict:** **PASS**

Release run by the deploy stage from `change/add-web-hosting`: the command ran once, exited 0
(`Released e153e5bc to dev. Smoke test passed.`). Release record: commit
`e153e5bca779a8a5900a1791a79b6095d6205eee`, branch `change/add-web-hosting`, 29 changed stacks.

## What was released

- The pre-approved release deployed the 29 stacks the release plan reported changed. Every
  stack's Lambda code bundles changed because the merged `origin/main` changed shared
  dependencies; no stack was added or removed, no live resource would be (or was) deleted or
  replaced, and no standing-charge resource was added. The only added/removed resource is the
  churn `AWS::Lambda::Version` logical-id rotation on `Galaxy-dev-Orchestration/PlanItemFunction`.
- **TM-1 fix (commit `2549e9a9`) is live:** `Galaxy-dev-ProjectManagement` deployed
  `services/project-management/src/project_management/deps.py` in the API function bundle (and
  the co-bundled project-management functions), pinning `Config(s3={'addressing_style': 'virtual'})`
  with the regional `endpoint_url` so presigned document PUT/GET URLs use the virtual-hosted
  documents-bucket host.
- **Hosting stack:** `Galaxy-dev-WebHosting` applied 6 changes (WebFirewallFunction bundle
  refresh); no distribution, bucket, certificate or origin changed.

## Addresses

- Studio: https://d3ilccxboutahx.cloudfront.net
- Project Portal: https://d1c89ifg7dyng9.cloudfront.net
- Stack outputs: `Galaxy-dev-WebHosting.StudioUrl`, `PortalUrl`, `WebAclArn`
  (`arn:aws:wafv2:us-east-1:203407759531:global/webacl/galaxy-dev-web/2e77c8b7-4195-400f-b5c8-c4055f6aca66`).

## Smoke results (release command, exit 0)

`scripts/release.mjs apply --target=dev` ran the shared smoke test after the release; it passed:

- health probe → HTTP 200, `status: "ok"`.
- unauthenticated 401 probes: event-hub, product-catalog and service-catalog → TMF 401
  (`MissingToken`); add-intake-routing-and-agreement checks passed.
- **Hosting checks (both apps):** deep-link page 200 with `<div id="root">` and
  `frame-ancestors 'none'` header; script served; `/runtime-config.js` carries the sign-in client
  id; unauthenticated `GET` of an API path through the app origin → 401; address matches
  `STUDIO_ORIGIN` / `PORTAL_ORIGIN` in `infra/lib/web-origins.ts`.

## Hosted document upload check (runbook §4a, TM-1)

A browser was available, so this was run as the runbook's browser steps with headless Chromium
(Playwright) against the public portal address; the `galaxy-pm` password was read at run time
from Secrets Manager and never printed or recorded.

1. **Sign-in:** opened `https://d1c89ifg7dyng9.cloudfront.net/projects/<projectId>/documents`
   for a `customer-a` project (id `5a7fbdca-69e5-42e4-9886-c93c107a30f6`, assigned to
   `galaxy-pm`), redirected to the Cognito hosted UI, signed in as `galaxy-pm`, and returned to
   the portal.
2. **Upload:** opened `/projects/<projectId>/documents`, clicked **Upload document**
   (`documents-upload-button`), set name `TM1 hosted upload check 2026-12-31T02:46:59Z`, type
   `sow`, scope project, chose a small PDF and submitted.
3. **Observed:**
   - `POST /tmf-api/projectManagement/v5/document/uploadIntent` through the portal origin
     returned **200** with an `uploadUrl` on
     **`https://galaxy-dev-project-management-documents.s3.us-east-2.amazonaws.com`**
     (virtual-hosted, HTTPS; an `uploadId` was returned) — not path-style
     `https://s3.us-east-2.amazonaws.com/...`.
   - The browser sent exactly one **PUT** to that same host, path
     `/project-documents-staging/<projectId>/<uploadId>`, and got **200** with
     `Access-Control-Allow-Origin: https://d1c89ifg7dyng9.cloudfront.net` and
     `Access-Control-Allow-Methods: GET, PUT`.
   - The upload dialog closed and the document appeared in the portal's documents table
     (name, type `sow`, scope Project, version `v1`). No console CSP violations were recorded.
   - Server-side confirmation through the portal origin as `galaxy-pm`:
     `GET /tmf-api/projectManagement/v5/document?customerProjectId=<projectId>` returned 200,
     `X-Total-Count: 4`, containing document `1ba1da7d-9077-4f58-b392-1ada05d8c4ab` (name above,
     type `sow`, version 1).

This also records the `galaxy-pm` browser sign-in that the previous deploy report listed as not
yet checked.

## Earlier sign-in check (task 3.3, previous deployment 2026-12-29)

The project owner signed in on 2026-12-29 (US Eastern) with the seeded `galaxy-admin` user:

| App | Page | Result |
|---|---|---|
| Studio | Orders | Order plans listed, with plan state, jeopardy and Open links |
| Studio | Reference data | Empty list. Dev holds no entries (`X-Total-Count` 0 for both catalogs), so this is correct |
| Project Portal | Unassigned queue | Customer projects listed |

Both apps show "Live updates are not configured" and poll every 30 seconds. That is
the accepted no-live setup (ADR-0047).

## Open before archiving

No blocking items. Code and security reviews are on record (`factory/review-code.md`,
`factory/review-security.md`, both PASS) and the test report is `factory/test-report.md`.

Advisory minors carried forward (non-blocking; owners fix major findings only):

- **TM-2 … TM-6 / CR-1 … CR-11 (devops-engineer):** API-behavior response headers policy, WAF
  custom-resource tagging on update/adopt, WAF handler logging, managed-rule-set ARN form, stale
  `DEMO_CALLBACK_URL`, no WAF log destination, stale origin constants after a distribution
  recreate (runbook §4a now notes the cleanup), and test-strength notes.
- **SEC-1 (backend-developer):** pre-existing `pillow` 13.0.0 advisory via `fpdf2` in `uv.lock`
  (not introduced by this change; track separately).
- **SEC-3 (tech-writer):** `docs/demo/add-web-hosting.md` and `CHANGELOG.md` still say no
  code/security review is on record; update at archive.
- **SV-1/SV-2 (product-analyst)**, **CR-9/CR-10** spec wording; **CR-11 (test-engineer)**
  `@vitest/coverage-v8` absent from the lockfile (vitest coverage SKIP with manual audit).
- Live load/latency measurement was not performed (explicit exclusion, test report).

## Cost and cleanup

The web firewall costs about **8 USD a month** (ADR-0048); CloudFront/S3/WAF request charges are
usage-based and negligible at showcase traffic. No resource added or changed by this release has
an always-on hourly charge.

Cleanup is the project owner's decision (nothing was torn down). A person, in a terminal, runs:

```bash
# whole dev environment (deletes every Galaxy-dev stack and its data; type "delete dev" to confirm)
node scripts/release.mjs teardown --target=dev
```

Hosting stack only (a person, from `infra/`):

```bash
npx cdk destroy Galaxy-dev-WebHosting --profile aws-toolkit
```

The WAF ACL delete can need a retry if CloudFront still holds the association; the ACL costs
~5 USD/month while orphaned.

## Rollback notes

CloudFormation rolls back a failed stack update automatically. This release changed only Lambda
code assets (in place) and the WebHosting firewall function/custom resource — no stateful
resource was replaced or deleted. To roll back, re-release an earlier commit through
`node scripts/release.mjs apply --target=dev` after merging it (never `cdk deploy` directly).

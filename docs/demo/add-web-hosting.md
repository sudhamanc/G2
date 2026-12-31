# Demo: add-web-hosting — Galaxy Studio and the Project Portal on their public addresses

**Change `add-web-hosting`** (roadmap row 8c, `order-walking-skeleton`). Both apps
are served at public HTTPS addresses in dev: **Galaxy Studio** at
https://d3ilccxboutahx.cloudfront.net and the **Project Portal** at
https://d1c89ifg7dyng9.cloudfront.net. Each address serves the app itself (deep
links route to `index.html`) and forwards the TMF API paths that app calls, so the
browser talks to one origin and no API needs CORS. One web ACL protects both, and
sign-in uses the existing Cognito PKCE client, returning to the app's own address.
The portal also uploads and downloads documents with presigned S3 URLs; the upload
host is pinned to the exact virtual-hosted bucket host the portal's content
security policy allows (TM-1 fix).

~5 minutes of beats against the deployed dev environment, plus the setup below.
Deep-dive: [ADR-0048](../adr/0048-web-hosting-same-origin-cloudfront.md), design
[`openspec/changes/add-web-hosting/design.md`](../../openspec/changes/add-web-hosting/design.md),
delta specs
[`studio`](../../openspec/changes/add-web-hosting/specs/studio/spec.md) and
[`project-portal`](../../openspec/changes/add-web-hosting/specs/project-portal/spec.md),
runbook [deploy-dev §4a](../runbooks/deploy-dev.md#4a-web-apps-add-web-hosting),
deploy record
[`factory/deploy-report.md`](../../openspec/changes/add-web-hosting/factory/deploy-report.md).

> **Status to state up front.**
>
> - **Live updates are not configured** — the accepted position for this change
>   ([ADR-0047](../adr/0047-live-channel-interface-and-authorization.md); roadmap
>   row 8d is a separate planned feature). Both apps show
>   "Live updates are not configured — data refreshes at most every 30 seconds."
>   and poll every 30 seconds.
> - The 2026-12-29 owner sign-in check recorded `galaxy-admin` on both apps
>   (Studio Orders, Studio Reference data, Portal Unassigned queue). A
>   `galaxy-pm` **browser** sign-in is not recorded (its API reads return the
>   `customer-a` projects).
> - The live **hosted document upload** check is a release-time check
>   (runbook §4a) and is **not yet recorded**; the presign-host unit regression
>   test is green. The TM-1 fix is committed but has not been released yet.
> - No independent code or security review is on record for this change yet
>   (threat model cycle 2 is PASS).

## Setup (before the demo)

- **Deployed hosting stack.** `Galaxy-dev-WebHosting` is deployed and
  `infra/cdk-outputs.dev.json` holds its `StudioUrl` and `PortalUrl` outputs (and
  `Galaxy-dev-Identity`'s `UserPoolClientId`). The two addresses are the constants
  `STUDIO_ORIGIN` and `PORTAL_ORIGIN` in `infra/lib/web-origins.ts`.
- **Smoke.** From the repository root, `npm run smoke` includes the hosting
  checks (each app serves its page at a deep link, sends its security headers,
  serves its script and `/runtime-config.js` with the sign-in client id, returns
  **401** for an unauthenticated API call on its own address, and matches the
  origin constant in `infra/lib/web-origins.ts`). On the 2026-12-29 release these
  checks passed. Expected lines: `Studio … ✓` and `Portal … ✓` for each check;
  exit 0.
- **Users** (passwords are read at run time from Secrets Manager by secret name —
  never printed or stored): `galaxy-admin` (`galaxy/dev/identity/admin-user-password`),
  `galaxy-pm` (`galaxy/dev/identity/pm-user-password`, `customerProjectManager`,
  assigned to `customer-a`).
- **Seed data.**
  - Studio Orders and the Portal Unassigned queue showed live dev data on the
    2026-12-29 check (order plans with state, jeopardy and Open links; customer
    projects). Dev holds no reference-data entries, so Studio **Reference data**
    is legitimately empty (`X-Total-Count` 0).
  - For the order-detail plan graph, seed an order through the delivered chain as
    in [`docs/demo/add-vertical-slice-ui.md`](add-vertical-slice-ui.md) › Setup.
  - For the portal documents leg, the project and the upload fixtures follow
    [`docs/demo/add-project-documents-and-notes.md`](add-project-documents-and-notes.md)
    › Setup (a small PDF named here `SOW-demo.pdf`).
- **Browser.** Use a fresh profile for each app so the sign-in flow starts clean.

## The flow at a glance

```mermaid
sequenceDiagram
  participant B as Browser
  participant W as Web ACL (one, both apps)
  participant A as App address (CloudFront)
  participant C as Cognito hosted UI
  participant API as Component API Gateway
  participant S as Documents bucket (presigned)
  B->>W: open a deep link
  W->>A: allow
  A-->>B: index.html, /runtime-config.js, /assets/*
  B->>C: sign in (PKCE S256, public client)
  C-->>B: back to the app address with a code
  B->>A: GET /tmf-api/… with the in-memory token
  A->>API: forwarded, uncached (Authorization and Idempotency-Key kept)
  API-->>B: response, TMF error bodies unchanged
  B->>S: PUT/GET presigned URL (portal only, virtual-hosted host)
```

## Steps and expected results

### 1. Studio deep link and sign-in (1:00)

Open the deep link directly in a fresh browser profile:

`https://d3ilccxboutahx.cloudfront.net/operations/orders`

Sign in as `galaxy-admin` at the Cognito hosted UI.

**Expected:**

- Studio loads at that address (any path that is not `/assets/*` or
  `/runtime-config.js` is served `index.html`, so the deep link works without an
  error page). An unencrypted request redirects to HTTPS.
- Cognito returns to the app's own address signed in. The header shows the user
  (`current-user`) and **Sign out**; tokens stay in browser memory.
- `live-indicator` reads "Offline — polling every 30 s" and `live-stale-banner`
  reads **"Live updates are not configured — data refreshes at most every 30
  seconds."** from first load.
- The **Orders** screen (`order-operations-screen`) lists the plan projection
  with state, jeopardy and **Open** links (the 2026-12-29 owner check saw these).
  If dev has no plan yet, seed one per Setup.
- **Reference data** (`/operations/reference-data`) is empty in dev — correct,
  the catalogs hold no entries.

### 2. Settings and API calls on the same origin (1:00)

With the browser DevTools **Network** panel open, reload the Orders screen, then
run the two checks below.

```bash
# Public runtime settings — public identifiers only, no secret:
curl -s https://d3ilccxboutahx.cloudfront.net/runtime-config.js

# An API call with no token, through the app's own address:
curl -si https://d3ilccxboutahx.cloudfront.net/tmf-api/processFlowManagement/v4/processFlow | head -1
```

**Expected:**

- The app's API calls go to `https://d3ilccxboutahx.cloudfront.net/tmf-api/…` —
  its own origin, no CORS preflight — and carry the `Authorization` header.
- `/runtime-config.js` is
  `window.__GALAXY_CONFIG__ = {"VITE_COGNITO_DOMAIN":"https://<domain>.auth.us-east-2.amazoncognito.com","VITE_COGNITO_CLIENT_ID":"<public PKCE client id>","VITE_PRODUCT_ORDERING_API_BASE_URL":"/"};`
  — the Cognito domain, the public PKCE client id (matching `UserPoolClientId`)
  and the API base `/` (same origin). The client has no secret.
- The unauthenticated API call returns **401** with the interface's own **TMF
  `Error`** JSON body, not an HTML error page. The same call on the Portal
  (`https://d1c89ifg7dyng9.cloudfront.net/tmf-api/projectManagement/v5/customerProject`)
  also answers 401.
- API responses are not cached at the edge and the browser refuses to run
  scripts from other sites or show the app in another site's frame (see step 5).

Talking point: the edge is transparent — authentication and Cedar authorization
stay in the component APIs, and API error bodies are preserved because the
distribution has no custom error page.

### 3. Portal deep link and sign-in (0:45)

Open the deep link `https://d1c89ifg7dyng9.cloudfront.net/queue` in a fresh
profile and sign in as `galaxy-admin` (the recorded owner check). Optionally
sign in again as `galaxy-pm` (`customerProjectManager`, assigned to `customer-a`)
to show the assigned view — note that the `galaxy-pm` browser sign-in is not yet
recorded.

**Expected:**

- The Portal loads at the deep link with the same no-live banner as Studio.
- The **Unassigned queue** lists customer projects (the 2026-12-29 owner check:
  "Customer projects listed"). The root `/` redirects to `/follow-ups`.
- The portal's API reads (`/tmf-api/projectManagement/v5/…`) go to
  `https://d1c89ifg7dyng9.cloudfront.net`, its own origin.

### 4. The portal document upload host (the TM-1 check) (1:00)

As a caller allowed to upload on a project it is assigned to, open
`/projects/<projectId>/documents`, click **Upload document**
(`documents-upload-button`), set a name and type (for example `sow`, scope
project), choose `SOW-demo.pdf` and submit.

**Expected (spec scenario "Upload is allowed from the portal"):**

- The intent call (`POST /tmf-api/projectManagement/v5/document/uploadIntent` on
  the portal origin, with an `Idempotency-Key`) returns a presigned PUT URL on
  **`https://galaxy-dev-project-management-documents.s3.us-east-2.amazonaws.com/…`**.
- In the Network panel the browser PUTs the bytes directly to that host (no
  Cognito token; the URL is the credential, `Content-Type` pinned), the PUT
  returns **200**, the dialog closes and the document is listed.
- A **path-style** URL (`https://s3.us-east-2.amazonaws.com/…`) would mean the
  browser's content security policy blocked the PUT before sending it — the
  virtual-hosted addressing pin is missing.

**Status of this beat:** the project-management S3 client now pins
`botocore.config.Config(s3={'addressing_style': 'virtual'})` alongside the
regional `endpoint_url`, so presigned PUT/GET URLs use that exact host; the
regression test `services/project-management/tests/test_deps.py` asserts it
(4 passed locally). The live browser upload check is the release-time check in
runbook §4a and is **not yet recorded** — state that plainly if presenting before
the next release.

### 5. What protects the edge (0:30)

```bash
# Security headers on the app page:
curl -sI https://d3ilccxboutahx.cloudfront.net/operations/orders | grep -i '^content-security-policy\|^x-frame-options\|^strict-transport-security'
```

**Expected:** a content security policy with `script-src 'self'` and
`frame-ancestors 'none'`, `x-frame-options: DENY`, and
`strict-transport-security` — the app runs only its own scripts, refuses to be
framed by another site, and is HTTPS-only. One web ACL protects both addresses
(2,000 requests / 5 minutes per IP address, AWS known bad inputs, the AWS common
rule set with its 8 KB body-size rule in Count); the feature costs about 8 USD a
month (ADR-0048). Direct API Gateway calls bypass the firewall — an accepted
trade-off, the APIs still require a token and Cedar authorization.

## Talking points

- **TMF standards:** no API contract changed; the apps call the same published
  TMF APIs (TMF620, TMF622, TMF633, TMF672, TMF701 and project-management)
  through the same paths on their own origin. Unauthenticated calls still return
  the TMF `Error` 401, `Authorization` and `Idempotency-Key` are forwarded
  unchanged, and API error bodies reach the browser unmodified.
- **Catalog-driven orchestration:** untouched — this change is delivery. The
  same event-fed status projections drive the screens at the public address as
  on a developer's machine.
- **Sync and async on every edge:** no async flow, event, queue, table, agent or
  simulator was added or changed; the sync REST calls pass through uncached.
  Live updates are not configured (accepted); the apps poll every 30 seconds and
  the stale banner says so — roadmap row 8d is the separate live-channel feature.
- **AI agents:** none in this change. The apps and their API surface are
  unchanged, so future agents and MCP tools inherit the same authenticated,
  Cedar-authorized APIs.
- **Live onboarding:** none — no connector, mapping or registry entry is touched.
  The hosting stack is configuration-driven in the same spirit: one build serves
  any environment because the sign-in settings arrive at run time in
  `/runtime-config.js`.
- **Security and cost:** one web ACL for both apps; private app buckets readable
  only by their own distribution; tokens only in browser memory;
  `/runtime-config.js` holds public identifiers only. The portal's `connect-src`
  names exactly `'self'`, the Cognito sign-in host and the virtual-hosted
  documents bucket host — never `*.amazonaws.com` — and the presigned upload
  host matches it (TM-1). About 8 USD a month for the firewall (ADR-0048); the
  rest scales to zero.

## Cleanup

Nothing to tear down for the demo; the hosting stack and the ~8 USD/month web
firewall stay until the project owner decides to keep or remove them (ADR-0048).
Optional: remove any demo document uploaded in step 4 per
[`docs/demo/add-project-documents-and-notes.md`](add-project-documents-and-notes.md)
› Cleanup. Never delete stacks or demo data without the owner's decision.

## Status of the evidence

| Claim | Evidence at the docs stage |
|---|---|
| Both addresses, deep links, security headers, runtime config, 401 API pass-through, origin constants | Hosting checks in `scripts/smoke-test.mjs`; recorded as passed on the 2026-12-29 release in `factory/deploy-report.md`; stack code in `infra/lib/web-hosting-stack.ts` and constants in `infra/lib/web-origins.ts` |
| Studio Orders / Reference data and Portal Unassigned queue show dev data | 2026-12-29 owner sign-in check with `galaxy-admin` in `factory/deploy-report.md`; `galaxy-pm` browser sign-in is not recorded |
| Presigned upload URLs use the virtual-hosted documents host | `services/project-management/src/project_management/deps.py` (`get_s3()`); regression test `services/project-management/tests/test_deps.py` (4 passed in this checkout) |
| Live hosted document upload from the portal address | **Pending release check** — runbook §4a; not yet recorded |
| TM-1 fix released to dev | **Not yet** — commit `2549e9a9` (2026-12-30) follows the 2026-12-29 release; awaits the next pre-approved dev release |
| Live updates | **Not configured** — accepted (ADR-0047); roadmap row 8d is separate |
| Code and security review | **Not on record** — threat model cycle 2 is PASS; independent reviews are still to come |

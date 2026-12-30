# Design

## Context

See proposal.md for motivation. Constraints that shape the design:

- No API sends CORS headers. Both apps already default to calling APIs on their own origin.
- A CloudFront web ACL can only exist in `us-east-1`. The project's service control policy denies CloudFormation there but allows the WAF API.
- The hosting stack depends on the API stacks, which depend on Identity. Identity needs the app addresses for the sign-in client.

## Goals / Non-Goals

**Goals:** one HTTPS origin per app, release through `scripts/release.mjs`, no always-on compute.

**Non-Goals:** custom domain, live socket, changes to any API stack's CORS.

## Decisions

See [ADR-0048](../../../docs/adr/0048-web-hosting-same-origin-cloudfront.md) for the alternatives.

1. **One distribution per app, APIs on the same origin.** The distribution forwards the TMF paths the app calls to the owning HTTP API, uncached.
2. **The web ACL is a custom resource.** A function in `us-east-2` manages one named ACL through the WAF API.
3. **Settings arrive at run time.** The stack writes `/runtime-config.js` with the sign-in domain and client id, so one build works in any environment.
4. **App addresses are constants** in `infra/lib/web-origins.ts`, checked by the smoke test. The first release creates them. The second registers them with sign-in and the documents bucket.

## High-level design

```mermaid
flowchart LR
  U[Browser] --> W[Web ACL] --> S[Studio distribution] & P[Portal distribution]
  S --> SB[(Studio files)]
  P --> PB[(Portal files)]
  S --> A1[Orchestration, ordering and catalog APIs]
  P --> A2[Project, identity and ordering APIs]
  U --> C[Cognito sign-in]
  U -->|presigned| D[(Documents bucket)]
```

```mermaid
sequenceDiagram
  Browser->>App address: open a screen
  App address-->>Browser: page, settings, script
  Browser->>Cognito: sign in (PKCE)
  Cognito-->>Browser: back to the app address with a code
  Browser->>App address: GET /tmf-api/… with the token
  App address->>Component API: forwarded, not cached
  Component API-->>Browser: response, errors unchanged
```

- **TMF mapping and events:** none change. There is no asynchronous flow.
- **Cost:** about 8 USD a month for the ACL and three rules. The rest scales to zero.

## Detailed design

- **Contracts, tables, durable executions, agents:** none.
- **Routing:** a viewer function serves `index.html` for every address except `/assets/*` and `/runtime-config.js`. There is no distribution-wide error page, because it would replace the APIs' error bodies.
- **Caching:** hashed assets for a year, pages `no-cache` with an invalidation on release. Assets upload before the page that names them, and old ones stay for open tabs.
- **Security headers:** scripts from the app's origin only. Calls to its origin and sign-in only, plus the documents bucket for the portal. No framing. HSTS. The portal's `connect-src` names exactly three allowed destinations — `'self'`, the sign-in host, and the virtual-hosted documents-bucket host `https://<bucket>.s3.<region>.amazonaws.com` (today `https://galaxy-dev-project-management-documents.s3.us-east-2.amazonaws.com`) — and never a `*.amazonaws.com` wildcard or the path-style host `https://s3.<region>.amazonaws.com`.
- **Portal document uploads:** the project-management S3 client pins virtual-hosted addressing (`botocore.config.Config(s3={'addressing_style': 'virtual'})` alongside the explicit regional `endpoint_url` in `services/project-management/src/project_management/deps.py`), so presigned PUT and GET URLs are `https://galaxy-dev-project-management-documents.s3.us-east-2.amazonaws.com/<key>` — the exact host the portal's `connect-src` allows and the documents bucket's CORS accepts, with the origin restricted to the portal's own address. The addressing style stays pinned so the presigned upload host cannot drift back to path-style.
- **Firewall rules:** 2,000 requests per address in five minutes, AWS known bad inputs, and the AWS common set. The common set's 8 KB body limit only counts, since order and catalog requests are larger.
- **IAM:** the firewall function may list ACLs and write only `galaxy-dev-web`. The buckets can be read only by their own distribution.
- **Test design hooks:** a unit test in `services/project-management/tests/test_deps.py` asserts that a presigned upload URL produced by the real S3 client seam has the virtual-hosted documents-bucket host — equal to the host the portal's `connect-src` allows; a template test in `infra/test/web-hosting-stack.test.ts` asserts the portal response-headers policy's `connect-src` contains that exact documents-bucket host for the stack region and bucket name and contains no `*.amazonaws.com` wildcard; and a hosted-upload check (e2e or a recorded manual check in the deploy report) exercises the spec scenario "Upload is allowed from the portal" from the portal's public address, so presign-host/CSP/CORS drift fails a check.

## Risks / Trade-offs

- A recreated distribution gets a new address, and sign-in breaks until the constants change → the smoke test fails with the address to copy.
- The default certificate fixes the viewer TLS policy → acknowledged. A custom domain would lift it.
- The common rules could block a valid API request → sampled requests in WAF show the rule. Set it to count.

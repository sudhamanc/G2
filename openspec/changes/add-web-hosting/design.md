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
- **Security headers:** scripts from the app's origin only. Calls to its origin and sign-in only, plus the documents bucket for the portal. No framing. HSTS.
- **Firewall rules:** 2,000 requests per address in five minutes, AWS known bad inputs, and the AWS common set. The common set's 8 KB body limit only counts, since order and catalog requests are larger.
- **IAM:** the firewall function may list ACLs and write only `galaxy-dev-web`. The buckets can be read only by their own distribution.

## Risks / Trade-offs

- A recreated distribution gets a new address, and sign-in breaks until the constants change → the smoke test fails with the address to copy.
- The default certificate fixes the viewer TLS policy → acknowledged. A custom domain would lift it.
- The common rules could block a valid API request → sampled requests in WAF show the rule. Set it to count.

# ADR-0048: The web apps are hosted on CloudFront with their APIs on the same origin

- **Status:** Accepted
- **Date:** 2026-12-28
- **Deciders:** project owner (approved hosting and the firewall charge), reconciliation session
- **Change:** `add-web-hosting`

## Context

Studio and the Project Portal had no hosting. AGENTS.md §5 names S3, CloudFront and
WAF. The web ACL has a fixed monthly charge, so §7 needs this record and the owner's
approval. No API sends CORS headers. The project's service control policy denies
CloudFormation in `us-east-1`, the only Region where a CloudFront web ACL can exist.

## Decision

1. Each app has a private bucket and its own distribution. The distribution also
   forwards the TMF paths that app calls to the component APIs, uncached.
2. One web ACL protects both. A custom resource in `us-east-2` manages it through the
   WAF API. Cost: 5 USD for the ACL and 1 USD for each of three rules, about 8 USD a month.
3. The app addresses are constants in `infra/lib/web-origins.ts`. Identity and the
   documents bucket read them. The smoke test compares them with the live stack.
4. Each app reads its sign-in settings from `/runtime-config.js`, written by the stack.

## Alternatives

- **CORS on each API:** changes six API stacks, sends calls past the firewall and
  widens the browser's allowed destinations.
- **A CloudFormation stack in `us-east-1`:** denied by the service control policy.
- **No firewall:** saves 8 USD a month, but the owner approved it and §5 requires it.
- **A separate sign-in client per app:** every API and service would need to accept
  two more audiences.

## Consequences

- API calls through the apps pass the firewall. Direct calls to the API endpoints do not.
- A new API in an app needs a path in `infra/lib/web-hosting-stack.ts`. A live socket
  also needs its address in the content security policy.
- Recreating a distribution needs a second release to register the new address.

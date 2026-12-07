# Factory log: add-integration-hub

## 0. intake · factory · 2026-12-07T09:15Z
Restarted per human decision (was cancelled). Proposal + specs exist (ad0ce3e); design not started. Resuming at Stage 3 (HLD).

## 1. hld · solution-architect · PASS · 2026-12-07T10:25Z
HLD delivered (design.md, 875 lines): GALAXY_HUB_SEAM contract fixed by the delivered inventory-sync adapter (ADR-0011: invoke/poll wire shapes, stub-vs-http semantics, signed completion delivery, callbackId extension) — unblocks add-inventory-sync dispatch (m-0345 answered; seam flip = migration step 4). Completion routing ADR-0012. Registry, 4 transports, JSONata mappings, SSRF transport, rate limit, health, onboarding backend, CDK plan, NFRs. validate --strict passes.
- Issues: ADR numbers 0011/0012 collide with the merge-time plan (party-account keeps 0011; inventory-sync planned 0012). Merge-time renumber to be finalized across branches at merge.
- Decision: HLD gate met. Proceed to LLD (technical-designer).

## 2. lld · technical-designer · PASS · 2026-12-07T11:45Z
LLD delivered: contracts/openapi/integration-hub.yaml (2800 lines: TMF630 management API + GALAXY_HUB_SEAM invoke/poll pinned to the delivered inventory-sync adapter per ADR-0011 + signed callback receiver with HMAC + replay window; Redocly clean) and design.md ## Detailed design (~900 lines) answering all seven HLD question groups: DSQL/DynamoDB/S3 data model + OCC, 12-step invoke pipeline + 4 transports with error-classification predicate, jsonata-python decision, SSRF pinning, callback correlation/race-close/sweeper/durable-completion per ADR-0012, CDK layout, IAM, error model, test plan. No AsyncAPI (hub emits no bus events, confirmed). openspec --strict passes.
- Decision: LLD gate met. Proceed to threat model (security-reviewer).

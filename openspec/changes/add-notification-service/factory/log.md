# Factory log: add-notification-service

## 1. requirements · product-analyst · PASS · 2026-12-14T07:21:30Z
Scoped by consolidation roadmap row 17 (new notifications capability). Change created: proposal.md + specs/notifications/spec.md (9 ADDED reqs / 24 scenarios: hub-event consumption with dedup and ≤30s bound, rules-as-data, deadline sweep, six OM-PM-81 seed categories with at-risk disabled pending four-date model, recipient-scoped in-app + email with bounded retries, announcement events, scoped agent tool). Strict validation green. Decision m-1457.
- Artifacts: openspec/changes/add-notification-service/proposal.md,openspec/changes/add-notification-service/specs/notifications/spec.md
- Issues: none
- Decision: Gate PASS; dispatch HLD (solution-architect)
## 2. hld · solution-architect · PASS · 2026-12-14T09:22:47Z
HLD PASS: new notifications component — pure hub-event consumer (SQS+DLQ, two-layer event-id dedup), rules-as-data in DSQL behind a TMF630 API, checkpointed deadline sweep (once-per-item-per-due-date), SES/capture email transport with bounded retries + audited resend, hub announcements + best-effort AppSync live updates, scoped read-only MCP tool. ADRs 0026-0028 (numbers collide with the parallel wave; renumber at cleanup). validate --strict green; m-1457 adopted, decision m-1495.
- Artifacts: openspec/changes/add-notification-service/design.md
- Issues: none
- Decision: Gate PASS; dispatch LLD (technical-designer) next. ADR renumber deferred to wave cleanup.
## 3. lld · technical-designer · PASS · 2026-12-14T15:00:38Z
LLD PASS: full ## Detailed design (12 subsections, all 11 HLD 'For detailed design' questions resolved) for the new notifications component — DSQL/DynamoDB data model (18 migrations, jsonb config blobs with jsonb_typeof CHECKs since DSQL has no array columns), four-Lambda handler set, recipient-resolution call chains verified against delivered contracts + CPQ seed, MCP tool surface, UI contract, per-function IAM, config matrix, error model, test hooks. Three NEW Redocly-clean zero-warning contracts: notifications OpenAPI (TMF630 rules + owner-scoped notifications + ops surface), AsyncAPI (2 announcement events + consumed-events), email-capture simulator. Applied m-0928 five-verb idempotency grant, m-1252 audience pattern, m-1254 per-function env split. validate --strict green; decision m-1599 (L1–L8), one HLD D3 refinement (component-scoped hub registrations) recorded challengeable on m-1495.
- Artifacts: openspec/changes/add-notification-service/design.md,contracts/openapi/notifications.yaml,contracts/asyncapi/notifications.yaml,contracts/openapi/simulators/email-capture.yaml
- Issues: none
- Decision: Gate PASS. All artifacts new files (no shared contention) — committed. Dispatch threat-model (security-reviewer).
## 4. threat-model · security-reviewer · CHANGES_REQUESTED · 2026-12-14T17:39:53Z
STRIDE threat model (301 lines) delivered but gate CHANGES_REQUESTED on 2 MAJOR design defects: TM-1 (m-1622) email-capture simulator capture surface unauthenticated (security: []) on a public API Gateway endpoint — 'only called from within AWS' does not hold without a VPC → anyone can read captured emails (PII + content) / inject fake captures; §8.6 violation + breaks all-simulators-auth precedent. TM-2 (m-1623) consumer writes the DynamoDB dedup marker BEFORE the DSQL commit → crash between leaves marker-present/notification-absent, redelivery acks → silent notification loss, contradicting the design's own guarantee. Plus 5 minors (TM-3 retention-vs-checkpoint re-notification, TM-4 rule-change audit, TM-5 email content-type/CR-LF, TM-6 AppSync per-user auth [red-flag→factory, acknowledged], TM-7 build hardening) + 6 build-verification items (V-1..V-6) to code review. All design findings owned by technical-designer.
- Artifacts: openspec/changes/add-notification-service/factory/threat-model.md
- Issues: threat-model-1 (major, technical-designer): TM-1 email-capture auth; threat-model-2 (major, technical-designer): TM-2 dedup-marker-after-commit; threat-model-3..7 (minor, technical-designer): TM-3..TM-5, TM-7 (TM-6 → factory, acknowledged m-1628)
- Decision: Route TM-1..TM-5,TM-7 to technical-designer to fix design.md + email-capture.yaml contract; then re-run threat model (cycle 1 of 2). Threat-model run 4ac2994d left open until the re-run PASSes.

# Factory log — add-event-hub

Initiative: **platform-foundations** (change 4 of 4). Branch: `change/add-identity-access`.
Delivered through the full factory pipeline (AGENTS.md §4.1). Active 2026-12-04 → 2026-12-05.

This log is a reconstructed stage summary (the running handoff log was not maintained inline
during the deploy/fix cycles; the per-stage artifacts and board threads are the primary record).

## Stage record

| Stage | Agent | Verdict | Outcome / key artifacts |
|---|---|---|---|
| scope + requirements | product-analyst | PASS | `proposal.md` + `specs/event-hub/spec.md` delta (commit eea20a5) |
| HLD | solution-architect | CHANGES_REQUESTED → resolved | `design.md` + ADR 0001/0002; **hld-1** (orderid scope) arbitrated by factory (board m-0025→m-0026): `orderid` required only on order-scoped events |
| LLD | technical-designer | PASS | OpenAPI 3.1 + AsyncAPI 3.0 contracts (Redocly-clean), detailed design (DDL, provisioning, redrive, dedupe, sweeper, IAM, Cedar); decisions D8/D9 (board m-0027→m-0029) |
| threat model | security-reviewer | CHANGES_REQUESTED → PASS | `threat-model.md` (STRIDE); 8 findings TM-01..08 fixed in an LLD rework (D10 M2M↔source binding, IAM-only internal triggers, boundary secrets guard, throttle, size bounds, sweeper quarantine) and re-verified |
| plan | delivery-planner | PASS | `tasks.md` — 28 owner-tagged tasks across 9 groups |
| build (service) | backend-developer | PASS | `services/event-hub` (grew 93→126→143 unit tests); board m-0030 secrets-guard false-positive arbitrated (m-0031: exempt controlled identifiers, additive `skip_bare_token_for`) |
| build (infra) | devops-engineer | PASS | `Galaxy-dev-EventHub` stack (cdk-nag clean, jest); rc-5 IAM trim |
| test (pre-deploy hardening) | test-engineer | PASS | Schemathesis contract suite + WSGI harness, envelope drift test, integration checks written, dependency audits; coverage event_hub 90% / py-common 92%; test-eh-1 (demo orderid) found + fixed by factory |
| review-code | code-reviewer | CHANGES_REQUESTED → PASS | rc-1..rc-5 fixed (DLQ visibility, persist-window compensation, OCC guard, sweeper containment, IAM/protocol trim); confirmation re-review PASS |
| review-security | security-reviewer | PASS | TM-01..08 verified in the built code; RS-01..03 fixed |
| docs | tech-writer | PASS | component README, py-common README, `docs/demo/add-event-hub.md`, teardown runbook §3d/§5 |
| deploy | devops-engineer → **factory takeover** | PASS | the devops dispatch crashed on a model-infrastructure error; the factory took over: **8 real-AWS deploy-smoke defects** fixed + redeployed, Act-4 demo green end-to-end, `deploy-report.md` |
| test (7.3 regression) | test-engineer | CHANGES_REQUESTED → PASS | 7.3 against dev found **test-eh-2/3/4/5** (product defects); backend fixed + factory redeployed + cleaned stranded dev state; regression re-run **9/9 GREEN**; 7.4 traceability finalized (21/21 scenarios, integration rows verified, coverage 88%/92%) |
| archive | factory | — | this change |

## Key arbitrations (collaboration board `.opencode/board/messages/`)

- **m-0025 → m-0026** (hld-1): `correlationid` always required; `orderid` only on order-scoped events.
- **m-0030 → m-0031**: the fail-closed secrets guard must exempt controlled catalog identifiers (additive `skip_bare_token_for`), not be weakened and not have the example renamed.
- **m-0039 → m-0040** (rc-3): one-active-per-consumer is enforced by a DB-level guard column + unique async index (DSQL OCC alone does not serialize check-then-insert on distinct PKs).
- **m-0044 / m-0045 / m-0046** (test-eh-2/3/4/5): the 7.3 integration defects — hub-owned-queue EventBridge delivery grant, `EventBusName` on disable/describe rule, dead-letter view dedupe, missing-DLQ tolerance. Fixed by backend-developer, verified by the 7.3 regression.

## The m-0015 lesson, twice over

Fake/moto-based unit + contract suites cannot catch real-AWS defects. This change hit that class
**twice**: 8 defects at deploy smoke (SQS `tags` casing, missing `sqs:TagQueue`/`events:TagResource`/
`events:PutTargets`, `QueueAlreadyExists` on pre-provisioned queues, `create_rule` vs `put_rule`+`put_targets`,
`put_rule` Tags shape, `events:PutRule` action name, DynamoDB client-vs-resource AttributeValue) and 4 more
at the 7.3 real-AWS integration run. Every one was invisible to the fakes and surfaced only against live AWS.
Full list: `deploy-report.md` and `test-report.md` §4. **Follow-up recorded:** a regression test that exercises
the boto3 adapters against the real API surface so these are caught pre-deploy in future.

## Notes

- **Deploy takeover:** the devops-engineer deploy dispatch died on a model-infrastructure error (context
  overflow + failed fallback); the factory took over the deploy directly (established practice when an agent
  dies repeatedly). The crashed agent's uncommitted ARN fix was reviewed, committed, and carried forward.
- **Keep decision:** the human decided to KEEP the deployed dev resources (do not clean up) — recorded, not
  re-asked at end of run.
- **Carried-forward follow-ups (not blockers):** npm-audit dev-tooling findings (m-0034, dependency-bump
  change); the adapter-vs-real-boto3 regression test; the 7.3 headless-browser limitation noted for
  identity-access; SR-01..03 / RC-01 / TM-01 / RC-10 from earlier changes.
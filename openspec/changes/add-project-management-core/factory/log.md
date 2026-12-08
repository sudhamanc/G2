# Factory log: add-project-management-core

## 1. scope + requirements · product-analyst · PASS · 2026-12-08T08:21Z
Scoped as one change (roadmap #6). proposal.md + specs/project-management/spec.md deltas (3 ADDED, 4 MODIFIED, 1 REMOVED with migration — appointments deferred to #7; 8 requirements / 20 scenarios). Covers event-fed project/site/milestone creation from TMF622 orders, TMF630 customerProject API with idempotency + TMF errors, milestone jeopardy roll-up, RAID/tasks, assigned-customer scoping, five galaxy.project-management events. Appointments (TMF646) + exportable status reports deferred to roadmap #7. validate --strict passes; committed b9ec84a.
- Artifacts: openspec/changes/add-project-management-core/{proposal.md,specs/project-management/spec.md}
- Issues: none (note: 1 REMOVED requirement with migration — the spec sync at archive handles it)
- Decision: FAST TRACK — dispatch the technical-designer for ONE combined HLD+LLD design pass; keep the key contracts (contract-first).

## 2. design (fast-track combined HLD+LLD) · technical-designer · PASS · 2026-12-08T08:56Z
Combined fast-track design + 2 contracts landed (d8b2da0). design.md: High-level + Detailed (11 decisions D1-D11; 9-table DSQL model + outbox; event-fed consumer projection; Cedar PM scoping; error model; test hooks). Contracts: contracts/openapi/project-management.yaml (TMF630 customerProject + projectSite/milestone read-only + raItem/projectTask, 16 operations) + contracts/asyncapi/project-management.yaml (the five galaxy.project-management events + consumed product-ordering channels + orchestration jeopardy forward-seam) — both Redocly-valid. openspec validate --strict passes. Forward seam flagged: the milestone-jeopardy trigger is an event owned by orchestration (skeleton #6, undelivered) — the roll-up logic is delivered + unit-tested, tests seed the signal directly. The #7 boundary (appointments TMF646 + exportable reports) is noted.
- Artifacts: openspec/changes/add-project-management-core/design.md, contracts/openapi/project-management.yaml, contracts/asyncapi/project-management.yaml
- Issues: none (forward seam noted)
- Decision: FAST TRACK — dispatch the security-reviewer for the lean pre-build threat sketch (Cedar PM scoping, event-fed projection, the customerProject API); then plan.

## 3. threat-model (fast-track lean sketch) · security-reviewer · PASS · 2026-12-08T08:57Z
Lean pre-build threat sketch written (12 key threats + mitigations; 4afe3e4). Top pre-build concerns: T1/T2 Cedar PM scoping fail-closed on all 16 ops (403 with no data); T3/T4 mass assignment + injection via closed models + parameterized SQL; T5/T6 event-fed projection treats events as triggers only (M2M read-back, dedupe, validated jeopardy seam). Plus secrets hygiene, least-privilege IAM, the #7 boundary. Full STRIDE model + security review deferred to post-build.
- Artifacts: openspec/changes/add-project-management-core/factory/threat-model.md
- Issues: none (threat-sketch mitigations carried)
- Decision: FAST TRACK — dispatch the delivery-planner for tasks.md (owner-tagged); the build carries the threat-sketch mitigations.

## 4. plan · delivery-planner · PASS · 2026-12-08T08:59Z
tasks.md written — 24 owner-tagged verifiable tasks across 10 dependency-ordered groups (backend 13, devops 4, test 4, tech-writer 3 deferred post-build). Group 7 (infra) parallel with groups 2-6 after 1.2; deploy stage marked; threat-sketch T1-T12 mapped to tasks; all 24 spec scenarios covered by unit-test verifies + the test-engineer traceability task. Docs group deferred to post-build per the fast track. The orchestration jeopardy forward seam + the #7 boundary (no appointments/reports) carried explicitly. validate --strict passes; committed acf3da2.
- Artifacts: openspec/changes/add-project-management-core/tasks.md
- Issues: none
- Decision: FAST TRACK — dispatch the build (backend-developer for groups 1-6, devops-engineer for the group 7 infra in mode build); test + docs + deploy are separate stages.

## 5. build (backend groups 1-6) · backend-developer · PASS · 2026-12-08T09:17Z
Groups 1-6 implemented + committed per group (f3a4792, fbb68e9, cc604e6, deb30ce, 81506d4): contracts confirmed (16 ops, closed payloads, forward-seam shape), service scaffolded, 8 tables + 12 async indexes + outbox with parity test, parameterized repository with lost-race retry, pure domain (state machines, roll-ups, jeopardy validation), the 16-op API with fail-closed Cedar scoping + idempotent commands, five outbox events with M2M publish, the event-fed projection + SQS consumer (jeopardy seam inert until orchestration). 175 unit tests green; ruff/mypy --strict clean. Threat-sketch T1-T12 carried. Tasks 1.1-6.3 ticked.
- Issues: build-1 (minor, technical-designer) — design §3 step 2 says customer resolution goes via party-account but §8 carries no party-account URL; the build reads the customer external id directly from the order relatedParty (m-0783). Also design §2 project_site DDL omits rolled_up_status (task 6.2 migration adds the typed column).
- Decision: dispatch the technical-designer to reconcile build-1 — assess whether relatedParty resolution is acceptable for PM scoping (the customer reference must match the party-account/identity-access assignment) vs requiring party-account resolution; reconcile the design doc + specify any build change. Devops infra (group 7) still building.

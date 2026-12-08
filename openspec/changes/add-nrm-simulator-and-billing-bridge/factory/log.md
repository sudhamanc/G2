# Factory log: add-nrm-simulator-and-billing-bridge

## 1. scope + requirements · product-analyst · PASS · 2026-12-08T08:20Z
Scoped as a single change per roadmap #4. proposal.md + delta specs: billing-bridge (6 MODIFIED, 3 ADDED: registry-resolved billing system, TMF630 instruction state machine with PONR at dispatch, sync/async idempotent entry, fallout with bounded retries, TMF688 events) + simulators (4 ADDED: vendor-style NRM API, scripted scenarios, admin-protected control API, resettable charge history). 13 requirements / 44 scenarios; validate --strict passes; committed 13cc494.
- Artifacts: openspec/changes/add-nrm-simulator-and-billing-bridge/{proposal.md,specs/billing-bridge/spec.md,specs/simulators/spec.md}
- Issues: none
- Decision: FAST TRACK — dispatch the technical-designer for ONE combined HLD+LLD design pass; keep the key contracts (contract-first).

## 2. design (fast-track combined HLD+LLD) · technical-designer · PASS · 2026-12-08T08:30Z
Combined fast-track design delivered: design.md with High-level design (D1-D13: registry-resolved billing system, PONR-at-dispatch state machine, dual-entry idempotency, fallout, events) + Detailed design (16 sections: DSQL data model, hub seam, handlers, sweeper, NRM simulator, CDK/IAM, error model, test hooks). 3 contract-first files (billing-bridge OpenAPI, NRM simulator OpenAPI, billing-bridge AsyncAPI), all Redocly-clean; openspec validate --strict passes. Commits d226493 + 1663305. Board threads answered/resolved; design decisions posted for challenge.
- Artifacts: openspec/changes/add-nrm-simulator-and-billing-bridge/design.md, contracts/openapi/billing-bridge.yaml, contracts/openapi/simulators/nrm.yaml, contracts/asyncapi/billing-bridge.yaml
- Issues: none
- Decision: FAST TRACK — dispatch the security-reviewer for the lean pre-build threat sketch (full threat model + security review come after build, before archive); then plan.

## 3. threat-model (fast-track lean sketch) · security-reviewer · PASS · 2026-12-08T08:30Z
Lean pre-build threat sketch written (11 threats + required mitigations; da8641f). Top pre-build concerns: (1) no double-charge — all three idempotency layers must hold, retries never use a new key; (2) PONR-at-dispatch enforced via guarded transitions only; (3) split-secret callback topology (TM-IS-01/04) — the simulator never holds the receiver secret. Full STRIDE + security review deferred to post-build. Red-flag m-0778: billingAccountId accepted unverified from the submitter payload — build must record it verbatim for audit; verify-vs-party-account decision deferred to the post-build threat model.
- Artifacts: openspec/changes/add-nrm-simulator-and-billing-bridge/factory/threat-model.md
- Issues: m-0778 (red-flag, build must record billingAccountId verbatim for audit)
- Decision: FAST TRACK — dispatch the delivery-planner for tasks.md (owner-tagged, verifiable); the build carries the threat-sketch mitigations + the m-0778 audit note.

## 4. plan · delivery-planner · PASS · 2026-12-08T08:34Z
tasks.md written — 32 owner-tagged verifiable tasks in 11 dependency-ordered groups; groups 7 (simulator) + 8 (infra) run parallel with groups 2-6 (service); deploy group marked deploy-stage, docs group deferred to post-build per the fast track. All threat-sketch mitigations + red-flag m-0778 (billingAccountId verbatim audit) carried; all 44 spec scenarios covered + traced by task 9.4. validate --strict passes; committed 7bfa712.
- Artifacts: openspec/changes/add-nrm-simulator-and-billing-bridge/tasks.md
- Issues: none
- Decision: FAST TRACK — dispatch the build (backend-developer for the service + simulator groups, devops-engineer for the infra group in mode build); test + docs + deploy are separate stages.

## 5. build (infra group 8) · devops-engineer · PASS · 2026-12-08T09:05Z
Group 8 (8.1-8.3) built + committed: additive entries (PUBLISHER_REGISTRY, Cedar schema actions submitBillingInstruction/manageBillingInstruction, outbox table billing_bridge_outbox), Galaxy-dev-BillingBridge (TM-IS-04 env/grant split, scoped submitter queue grant, migration CR with byte-identical SQL parity, HubCallerSeed CR, 4 CfnPolicies, receiver-secret TM-IS-01 split) + Galaxy-dev-NrmSimulator (hub-managed registry callback secret, never the receiver secret). Infra lint+tsc+jest 405/405 (57 new assertions) + cdk synth nag-clean. Root infra:check fails only on the backend in-progress services/billing-bridge lint (their scope). Not deployed.
- Artifacts: infra/lib/{billing-bridge-stack,nrm-simulator-stack}.ts, infra/lambda/billing-bridge-migrations/, infra/bin/galaxy.ts, infra/test/{billing-bridge,nrm-simulator}-stack.test.ts
- Issues: none
- Decision: build partial — infra (group 8) done; backend (groups 1-7) still building. Test stage waits for the backend.

## 6. build (backend groups 1-7) · backend-developer · PASS · 2026-12-08T09:16Z
Groups 1-7 implemented + committed per group: billing-bridge service (TMF630-style charge start/stop instructions over sync+async with one idempotent handler, registry-resolved kind=billing target, per-order-item billing-state projection, fallout with bounded retries, HMAC callback receiver, reconciliation sweeper) + NRM simulator (vendor-style billing API, five scripted deterministic scenarios, admin-protected control API, split-secret callback signing). 242 unit tests green (178 billing-bridge + 64 nrm-simulator); ruff + mypy --strict clean on both. Threat mitigations carried: three idempotency layers with same-key re-dispatch (no double-charge), PONR-at-dispatch guarded transitions, split-secret callback topology (simulator reads only the registry-entry secret), billingAccountId recorded verbatim (m-0778). Group 8 (infra) completed in parallel (devops). Tasks 1.1-7.2 ticked.
- Artifacts: services/billing-bridge/, simulators/nrm/
- Issues: none
- Decision: BUILD COMPLETE (backend 1-7 + infra 8). FAST TRACK — dispatch risk-based testing (test-engineer group 9, real-AWS 9.3 after deploy) + code review (code-reviewer) + full threat model & security review (security-reviewer) in parallel; then deploy, docs (deferred), archive.

## 7. review-security (full threat model + security review) · security-reviewer · PASS · 2026-12-08T09:19Z
Full STRIDE threat model written (factory/threat-model.md, 20 threats T-1..T-20 + Galaxy-specific checks + accepted residuals) + security code review complete (factory/review-security.md). PASS — 0 blockers, 0 majors, 2 advisory minors. All threat-model mitigations verified in code (three idempotency layers, PONR-at-dispatch, HMAC callback + TM-IS-01/04 split-secret topology, url_guard, least-privilege IAM, m-0778 verbatim audit); m-0778 decision resolved (accepted verbatim-audit risk, verify-vs-party-account deferred). 242 tests green, npm audit + pip-audit clean, cdk-nag clean, secrets grep clean. Minors: SEC-01 (hub_adapter.py:491 interpolates the unvalidated productSpecification.id into the catalog URL path — encode or validate; m-0783), SEC-02 (repository.py:422 external-ref lookup not scoped by state/kind — theoretical mis-correlation; m-0784).
- Decision: security review PASS (minors advisory, non-blocking). The code review + test are still running — batch SEC-01/SEC-02 + the code-review/test findings into ONE backend-developer fix dispatch once they land, then regression + re-review.

## 8. review-code · code-reviewer · CHANGES_REQUESTED · 2026-12-08T09:21Z
Build architecturally sound (PONR-at-dispatch, three idempotency layers, same-key re-dispatch, TM-IS-01/04 secret splits carried; 242 unit + 45 infra tests green, ruff/mypy --strict clean). 1 major + 4 minor + 4 nit. MAJOR review-code-1 (CR-BB-01): charge-stop without billingAccount returns a 201 violating the BillingInstruction schema (billingAccount.id \"\") — resolve/validate the recorded account from billing_state (accept.py:362-368,428; instructions.py:212-217). MINORS: CR-BB-02 (callback externalRef correlation can misconfirm a sent charge-stop — overlaps security SEC-02), CR-BB-03 (sweeper treats definitive poll failed as pending + polls startCharge for stops), CR-SIM-01 (simulator stop record overwrites the start record), CR-SIM-02 (late-confirmation callbackDelayMs 300000 == function timeout 300s so the callback never fires). Nits CR-BB-04/05/06 + CR-SIM-03 (non-blocking follow-ups). Board m-0785..m-0790 to backend-developer.
- Decision: the test is still running — batch CR-BB-01 (major) + the minors + security SEC-01/SEC-02 + any test findings into ONE backend-developer fix dispatch once the test lands, then regression + re-review. Cycle 1 of 2.

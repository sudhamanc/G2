# Factory log: add-fulfillment-simulators

## 1. scope · factory · PASS · 2026-12-14T06:56:49Z
Scoped by existing roadmap order-walking-skeleton row 8 (add-fulfillment-simulators); deps met (integration-hub done, orchestration archived 2026-12-12); user authorized parallel wave across ready roadmap changes
- Artifacts: none
- Issues: none
- Decision: Proceed straight to requirements (roadmap already scoped the change)
## 2. requirements · product-analyst · PASS · 2026-12-14T06:56:49Z
Change created: proposal.md + specs/simulators/spec.md (10 ADDED requirements, 33 scenarios: idempotent acceptance, signed callbacks per hub contract with pollable fallback, seeded deterministic scenario set incl. rejection-after-accept and partial-failure, config without redeploy, admin-protected control APIs, work history, in-flight cancellation). openspec validate --strict passes. Decision m-1445: delta stays inside simulators capability
- Artifacts: openspec/changes/add-fulfillment-simulators/proposal.md,openspec/changes/add-fulfillment-simulators/specs/simulators/spec.md
- Issues: none
- Decision: Gate PASS; proceed to HLD (solution-architect)
## 3. hld · solution-architect · PASS · 2026-12-14T09:26:14Z
HLD PASS: two ADR-0008-shaped standalone stacks (Galaxy-dev-CosmosSimulator, Galaxy-dev-OsoSimulator) over one shared vendor-profile-parameterized fulfillment-core library; vendor-style work APIs (distinct voices, data-defined work types); deterministic outcome plans with status materialized on read; six scripted scenarios with exact deterministic rules driving the Act-3 demo (partial-failure fan-out, rejection-after-accept saga, late-callback polling); admin-protected TMF630 control APIs; NEW two-lane delayed-due-time callback delivery pattern (ADR-0021, flagged for challenge) because unbounded spec callback delays exceed the delivered NRM inline approach. validate green; m-1445 adopted (m-1502), decision m-1503.
- Artifacts: openspec/changes/add-fulfillment-simulators/design.md
- Issues: ADR-0021 number collides with parallel wave (renumber at cleanup)
- Decision: Gate PASS; dispatch LLD (technical-designer).

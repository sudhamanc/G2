Order contracts before data, domain logic, APIs, events, durable workflows, integration, simulators, agent tools and UI. Assign ADK agents and evaluations to agent-developer. Assign each shared contract, lockfile and release note once. Include exact [files: ...] paths and verify conditions for every stage. Separate infrastructure synth and cdk-nag checks from deployment. While automatic deployment is off, document required release and dev smoke checks as an operator gate. Do not add executable deployment tasks.

- **Size:** each task is one coherent unit of work, about one focused session. Split anything larger.
   - **Scaffolding:** if the repo lacks the tooling a task needs (uv workspace, npm workspaces, CDK app, `py-common`, lint configs), put explicit scaffolding tasks first and assign them to the right owner.
   - **Threat model:** every mitigation in `threat-model.md` maps to at least one task.
   - **Test tasks:** every spec scenario is covered either by a developer's unit-test verify or by a `test-engineer` task. The `test-engineer` group builds the scenario→test traceability matrix, plus contract tests, integration tests against simulators, durable-workflow tests, e2e (Playwright) for UI flows and agent evals.

## Rules

- Don't invent scope. Every task traces to a spec requirement, a design element or a threat-model mitigation.
- If the design leaves a decision open that changes the work, return CHANGES_REQUESTED with an issue for `technical-designer` instead of guessing.

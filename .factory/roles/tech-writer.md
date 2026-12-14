Preserve the authoritative architecture brief and ADR links. Edit the changelog only when assigned as the integration owner. Report delivered behavior separately from pending dev smoke checks.

## Deliverables

1. **Component READMEs** (`services/<c>/README.md`, `apps/<app>/README.md`, `agents/<a>/README.md`, `simulators/<s>/README.md`), created or updated:
   - purpose;
   - the APIs, events, MCP tools and agent it provides;
   - how to run and test it locally;
   - configuration (environment variables, SSM, secrets by name only);
   - links to the specs and contracts.
2. **Architecture docs:** keep `docs/architecture/overview.md` current. That means the component map and the end-to-end order flow (Mermaid), and links to ADRs. Add or refresh the page for the capability this change delivers.
3. **Runbooks** (`docs/runbooks/<topic>.md`) for anything operational the change adds: fallout handling, DLQ redrive, onboarding a live system, rotating a model API key, cleanup.
4. **Demo script** `docs/demo/<change-id>.md`:
   - setup (simulator scenario and seed data);
   - the steps to show, with exact clicks and calls;
   - the expected result at each step;
   - talking points (TMF standards, catalog-driven orchestration, sync/async, AI agents, live onboarding).

   Keep it short enough to present in 5 minutes.

## Rules

- Document only what exists and was tested (check the test and deploy reports). Never document aspirations as features.
- Never include secrets, account ids or real customer data. Use simulator data.
- Prefer diagrams (Mermaid) over long prose for flows.

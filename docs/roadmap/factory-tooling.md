# Roadmap: Factory Tooling

Goal: Track changes to the local delivery tooling separately from the product roadmaps, so they reserve only their own files and no product feature waits for them.

Assumptions:
- Nothing here changes a product component from AGENTS.md §2.1. The changes run locally and need no deployment.

| # | Change id | Title | Capabilities | Depends on | Demo value | Status | Writes |
|---|-----------|-------|--------------|------------|------------|--------|--------|
| 1 | add-factory-command-center | Local delivery monitoring, investigation, planning and operator control | factory-command-center | - | An operator follows a deploy verdict to its pending verification and trace, then pauses, resumes and retries a disposable run once | in-progress | scripts/board, scripts/board-ui.mjs, scripts/factory-board.mjs, scripts/factory-gate.mjs, scripts/factory-log.mjs, contracts/openapi/factory-board.yaml, tests/board, docs/runbooks/factory-command-center.md, docs/demo/add-factory-command-center.md |

Sequencing notes:
- Change 1 has one open task (6.2, final reviews). The shared Factory dashboard has since replaced the board UI for daily use, so confirm the remaining scope with the owner before finishing it. See [docs/factory.md](../factory.md#switch-an-existing-checkout).

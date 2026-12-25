# Shared Factory migration checks

This is an offline migration record. It grants no test receipt, code review, security approval or permission to deploy.

## Baseline

Galaxy main at `09ee33861f0d4fe74aec443798dbeadea6fa54ca`, shared Factory at `a16d7b7b0d856f333dd13e9143bb8d72ed44843b`. The source files in the installed CLI, shared modules, templates and relevant trace components matched the reviewed Git objects.

| Scenario | Evidence |
|---|---|
| Rebuild the roster | `node .factory/verify.mjs` compared the 13 neutral role files and three commands with their rendered content and checked the Galaxy role profiles and skills. |
| Separate feature approvals | In-memory feature rendering on the migration branch granted the test report and two review reports only to their respective owners. Shared Factory regression checks cover stale approvals. No live permission prompts were exercised. |
| Inspect existing work | Git comparison preserved the original archive, in-flight command-center change, board records, canonical architecture brief, ADRs and installed project skills. All 67 original roadmap rows retained their identities, titles, capabilities, demo criteria and statuses. |
| Trace a new assignment | A synthetic trace retained its Galaxy stage seed, emitted the project tag and recorded distinct UUIDs. Both legacy and JSON summaries were read. No exporter or account was contacted. |
| Isolate unrelated activity | Two simultaneous dispatches with missing context produced no inferred trace. Malformed UUIDs and overlong feature IDs were rejected. |

## Historical data

The dashboard reader found 20 archives, 465 stage entries, 768 root threads and the existing active change. All 1,438 board records parsed. Every parent link resolved. Ten historical nested replies are indexed in the [runbook](../../../../docs/runbooks/factory-command-center.md#historical-nested-replies). One ambiguous stakeholder dependency remains blocked pending clarification of row 19.

## Cutover gates

- Run `npx openspec validate migrate-shared-factory --strict` and the existing project tracing test suite in a full trusted Galaxy checkout. Review the generated permissions and remaining operator decisions independently.
- Follow the [cutover procedure](../../../../docs/factory.md#switch-an-existing-checkout). Verify project-scoped traces and the legacy history with approved access. Confirm a held run cannot dispatch and that declining a protected operation prevents it.
- Obtain the required reviews and archive the migration through the project workflow. Reconcile the pre-existing command-center change before enabling new parallel reservations. Unscoped active work deliberately occupies the coordinator.

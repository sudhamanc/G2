# project-management MCP tool surface

Task 9.1/9.2 of `add-pm-assignment-and-checklists`: the tool surface and eval
cases the **project-status agent** wires up when the `ai-agents` runtime lands
(`agents/project-status` — not yet in the tree; board m-1732). Extended by
`add-project-hierarchy-model` task 2.6 with the rolloutGroup/release commands
and the release-aware site reads (board m-4175).

| File | What it is |
|---|---|
| `tool-manifest.json` | The 23 MCP tool definitions for the project-management AgentCore Gateway target (design › MCP and agents table, 1:1): the 12 delivered by `add-pm-assignment-and-checklists` plus the 11 hierarchy tools added by `add-project-hierarchy-model` task 2.6 — 9 rolloutGroup/release commands (all side-effecting, confirmation-required) and 2 release-aware site reads (`getProjectSite`, `listProjectSite`). |
| `validate_manifest.py` | Validation script: checks the manifest against the design table 1:1 (names, backing operations, inputs, auth mode, confirmation flags) and that every backing operationId exists in `contracts/openapi/project-management.yaml`. Run: `uv run python mcp/validate_manifest.py`. |
| `evals/project-status.eval.json` | The ten project-status agent eval cases (design › MCP and agents › Eval cases): the five delivered plus the five hierarchy cases added by `add-project-hierarchy-model` task 2.6 (2 release-aware site reads + 3 new rejection reasons — `409 SiteReleased`, `409 SiteAlreadyReleased`, `400 InvalidInput` blank name). Moves to `agents/project-status/evals/` when the runtime lands; `adk eval` runs them against the `eval` profile. |

## Invariants the manifest encodes

- **Auth propagation:** every tool call carries the **calling user's Cognito
  token** (`authMode: callerToken`) — no service-account bypass. The same
  Cedar decisions scope every tool, so an agent can never see another user's
  follow-ups or another PM's overdue tasks (HLD Security; threat-model S14).
- **Side-effecting tools** (the 18 mutating tools — the 9 delivered plus the 9
  rolloutGroup/release commands) require an explicit user confirmation turn
  before invocation and are checked against Verified Permissions for that user
  (delivered permission model, AGENTS.md §2.5). The 5 reads (3 delivered +
  `getProjectSite` / `listProjectSite`) carry no confirmation.
- **Tool output is untrusted content** (`outputHandling:
  untrusted-render-only`) — task titles, bypass reasons and evidence refs are
  rendered, never executed (threat-model S14/B7 prompt-injection rule).

## Hierarchy tools (add-project-hierarchy-model, task 2.6)

The 11 tools added by `add-project-hierarchy-model` (names mirror the contract
operationIds; `authMode: callerToken`, `outputHandling:
untrusted-render-only`):

- **9 rolloutGroup/release commands** — all `sideEffecting` +
  `requiresUserConfirmation`: `createRolloutGroup`, `updateRolloutGroup`,
  `assignRolloutGroupManager`, `assignRolloutGroupSite`,
  `removeRolloutGroupSite`, `createRelease`, `addReleaseSite`,
  `removeReleaseSite`, `releaseRelease`.
- **2 release-aware site reads** — `getProjectSite`, `listProjectSite`
  (release state, derived change path, rollout-group / release filters; the
  internal `releaseView` read is M2M-only and deliberately **not** an agent
  tool).

The 12 delivered tools (`getUnassignedQueue`, `claimProject`, `assignProject`,
`transferProject`, `recallTask`, `bypassTask`, `transferTask`,
`completeChecklistItem`, `markProjectReadyForExecution`, `closeProject`,
`getOverdueTasks`, `getMyFollowUps`) are unchanged.
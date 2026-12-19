# project-management MCP tool surface

Task 9.1/9.2 of `add-pm-assignment-and-checklists`: the tool surface and eval
cases the **project-status agent** wires up when the `ai-agents` runtime lands
(`agents/project-status` — not yet in the tree; board m-1732).

| File | What it is |
|---|---|
| `tool-manifest.json` | The 12 MCP tool definitions for the project-management AgentCore Gateway target (design › MCP and agents table, 1:1). |
| `validate_manifest.py` | Validation script: checks the manifest against the design table 1:1 (names, backing operations, inputs, auth mode, confirmation flags) and that every backing operationId exists in `contracts/openapi/project-management.yaml`. Run: `uv run python mcp/validate_manifest.py`. |
| `evals/project-status.eval.json` | The five project-status agent eval cases (design › MCP and agents › Eval cases). Moves to `agents/project-status/evals/` when the runtime lands; `adk eval` runs them against the `eval` profile. |

## Invariants the manifest encodes

- **Auth propagation:** every tool call carries the **calling user's Cognito
  token** (`authMode: callerToken`) — no service-account bypass. The same
  Cedar decisions scope every tool, so an agent can never see another user's
  follow-ups or another PM's overdue tasks (HLD Security; threat-model S14).
- **Side-effecting tools** (the 9 mutating tools) require an explicit user
  confirmation turn before invocation and are checked against Verified
  Permissions for that user (delivered permission model, AGENTS.md §2.5).
- **Tool output is untrusted content** (`outputHandling:
  untrusted-render-only`) — task titles, bypass reasons and evidence refs are
  rendered, never executed (threat-model S14/B7 prompt-injection rule).
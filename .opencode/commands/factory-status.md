---
description: Show the software factory's status across roadmaps and OpenSpec changes (read-only)
agent: factory
subagent: false
---

Report the factory's status. **Do not change any files and do not start any subagents.**

1. Run `npx openspec list --json` and `npx openspec status --all --json`.
2. Read each roadmap in `docs/roadmap/*.md` (status column only).
3. For each active change, read the last entry of `openspec/changes/<id>/factory/log.md`, if it exists.

Reply with a compact table: change id, current stage, last status, open issues, and next step. Below it, list any BLOCKED items waiting on the human.

$ARGUMENTS

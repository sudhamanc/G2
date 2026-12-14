---
description: Resume the software factory on an existing OpenSpec change (or roadmap) from its last completed stage
agent: factory
subagent: false
---

Resume factory work on: $ARGUMENTS

If that is a change id, follow "Resuming" in your instructions: read `openspec/changes/$1/factory/log.md` and run `npx openspec status --change $1 --json`, then continue from the first stage whose gate is not met.

If it is a roadmap path or initiative id, run `node .factory/node_modules/software-factory/bin/software-factory.mjs dispatch <initiative-id>` in the coordinator checkout. Reconcile every current reservation, worktree and gate before claiming additional ready features. Never replay an uncertain dispatch.

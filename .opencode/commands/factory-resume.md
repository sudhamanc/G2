---
description: Resume the software factory on an existing OpenSpec change (or roadmap) from its last completed stage
agent: factory
subagent: false
---

Resume factory work on: $ARGUMENTS

If that is a change id, follow "Resuming" in your instructions: read `openspec/changes/$1/factory/log.md` and run `npx openspec status --change $1 --json`, then continue from the first stage whose gate is not met.

If it is a roadmap path or initiative id, find the first change in `docs/roadmap/` that is not `done` and continue from there.

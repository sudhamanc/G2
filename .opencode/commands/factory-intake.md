---
description: Interview the human and record a confirmed requirements document for the Galaxy 2.0 factory (no planning or build)
agent: factory
subagent: false
---

Requirements intake for: $ARGUMENTS

Follow "Requirements intake" in your instructions and load the `factory-requirements-intake` skill with the skill tool. Interview the human one question at a time, play back your understanding and have `product-analyst` write the approved document under `docs/requirements/`. Do not start Stage 0 or any other pipeline stage. Never run `node .factory/node_modules/software-factory/bin/software-factory.mjs intake confirm` yourself: ask the human to run it in their own terminal.

---
description: Diagnose a factory change's run from its log, board, gate and evidence records (read-only)
agent: factory
subagent: false
---

Diagnose the factory run described here: $ARGUMENTS

**Do not change any files and do not start any subagents.** Load the `factory-diagnosing-runs` skill with the skill tool and follow it. Start with `node .factory/node_modules/software-factory/bin/software-factory.mjs diagnose <change-id> --json` in the coordinator checkout. Cite a log line, thread, run or evidence key for every finding.

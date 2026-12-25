---
description: Run the Galaxy 2.0 software factory on a high-level requirement (scope → requirements → independent validation → design → plan → build → test → review → docs → archive)
agent: factory
subagent: false
---

New requirement for the software factory:

$ARGUMENTS

Run the full pipeline from your instructions, starting at Stage 0 (Intake). Work automatically through every stage and hand off to the specialist subagents. Stop only for BLOCKED escalations, a `--checkpoint plan` request, or the final report.

# Factory Command Center

## Problem
- Operators cannot tell whether a successful deployment still needs verification.
- The dashboard opens unrelated conversations when worktrees reuse message IDs.
- The dashboard loses the reader's place during refresh.

## Users and situations
One local operator of the Galaxy 2.0 software factory.
- After a successful deployment, deciding whether verification is still outstanding.
- Reading the dashboard while it refreshes.
- Working across worktrees that reuse message IDs.

## Outcomes
- One connected local experience at localhost:4711 with Overview, Kanban, Project Plan, Threads, Agents and Insights.
- Connects prerequisites, stage history, discussions and real factory traces.
- Explains readiness, critical paths, capacity projections, activity, utilization and cost from evidence.
- Allows confirmed, audited pause, resume and retry through cooperating factory runners.

Demo story: follow intake routing from a deploy PASS to the outstanding verification and its trace; explore what a simulator delay would move; pause a disposable run, observe acknowledgement, resume and verify a single retry in the audit history.

## Examples
| Case | Input or situation | Expected result |
|---|---|---|
| Typical: deploy PASS with outstanding verification | Follow intake routing from a deploy PASS to the outstanding verification and its trace. | The outstanding verification and its real factory trace are reached in one connected local experience. |
| Typical: what a simulator delay would move | Explore what a simulator delay would move. | Readiness and critical-path explanation show, from evidence, what the delay would move. |
| Typical: pause, resume and retry a disposable run | Pause a disposable run, observe acknowledgement, resume. | Acknowledgement is observed; the run resumes; the action is audited. |
| Boundary: verify a single retry in the audit history | After resuming the disposable run. | Exactly one retry is shown in the audit history. |
| Boundary: reused message IDs across worktrees | Worktrees reuse message IDs. | The dashboard does not open unrelated conversations. |
| Boundary: refresh while reading | The dashboard refreshes while the reader is reading. | The reader's place is not lost. |

## Constraints
- In scope: local dashboard, board CLI, log reader, factory dispatch protocol, operator documentation and tests; extend local board HTTP contracts.
- Assumptions stated in the playback:
  - One local operator.
  - Controls take effect at safe dispatch boundaries.
  - Existing records remain readable.
  - Forecasts are scenarios, not commitments.

## Out of scope
- Force-killing work.
- Bypassing approval gates.
- New cloud infrastructure.
- Changing the trace producer's export contract.

## Open questions
- None recorded in the playback.

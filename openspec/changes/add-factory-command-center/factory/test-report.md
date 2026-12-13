# Test report: add-factory-command-center

## Telemetry follow-up · 2026-12-13

05:51 UTC after AWS login: the board read all 13 historical observations. A fresh plugin process with no AWS_PROFILE received synthetic child-session events and wrapped a real README access check. The live Langfuse export returned through port 4711 with the expected stage → agent → tool ancestry (`360488da1c9145b0b5e6d6ed8a6c6cc2`, environment `smoke`, stage `telemetry-smoke`), and Chromium rendered the tool in the waterfall. This verifies the client-scoped profile, export and reader; actual OpenCode dispatch and model usage remain to be checked on a new factory run.

Both additional scenarios (“Recover historical factory sessions” and “Distinguish estimates and provider records”) passed in `tests/board/activity.test.mjs` and `browser.test.mjs`. Board 12/12, Node 92.10% lines, browser 1117/1222 nonblank lines; tracing plugin 101/101. Type checks, targeted lint and contract lint passed.

Live 4711 activity read: 6 supervisors, 164 children, 314 other specialists, none with positive reported cost. Conditional 304; Chromium confirmed both history and model breakdown during AWS expiry. The earlier trace smoke below counted only tagged roots: after ancestry repair, the same trace contained 13 observations including 3 agents, 4 generations and 2 usage snapshots. Rechecking live export with the client-scoped profile requires renewed AWS login and a new instrumented dispatch. The plugin's separate npm audit found 20 advisories (5 critical, 1 high, 14 moderate); no dependency changes.

## Initial release

Automated verdict: PASS · 2026-12-13 05:25 UTC · implementation `d036fdb3`

`node --test --experimental-test-coverage tests/board/*.test.mjs` on Node 26.8.1: 9 passed, 0 failed, 0 skipped. Chromium uses a disposable Git repository, real local HTTP server and CLI processes, and fixture trace data. No mutations to live discussions or existing runs.

| Requirement | Scenario | Passing evidence in tests/board |
|---|---|---|
| Consistent operational state | Verification follows deployment | state: Verification follows deployment; browser: overview to evidence |
| Consistent operational state | Reconcile scope | state: Reconcile scope |
| Safe conversations | Colliding roots | server: Cross-worktree writes, review permissions and conditional reads |
| Safe conversations | Review lifecycle | state: Colliding roots and review lifecycle; server: CLI transitions and unauthorized close |
| Navigable stable workspace | Refresh and reconnect | browser: offline/reconnect, focused draft, send and timeline scroll; server: 304 |
| Evidence-based planning | Change an assumption | state: Change an assumption; browser: timeline, critical path and forecast |
| Evidence-based planning | Incomplete dependency evidence | state: Incomplete dependency evidence, alphanumeric ranges and cycles |
| Live workload and observability | Investigate a run | server: Investigate a run and incomplete telemetry; browser: trace waterfall |
| Live workload and observability | Incomplete telemetry | server: missing pricing, unavailable provider and expired lease; browser: unavailable usage |
| Acknowledged operator controls | Pause and resume | browser: confirmed commands through HTTP and CLI; server: blocking checkpoint |
| Acknowledged operator controls | Retry once | browser: second dispatch refused; server: receipt after database reopen |
| Acknowledged operator controls | Reject unsupported actions | server: origin, stale attempt, missing runner, prohibited stage and budget |

Node line coverage 92.42% combined (69.96% branches); browser entry 931/1007 nonblank lines (92.45%, Chromium precise ranges). Browser test includes 375px viewport. Desktop inspected at 1230 and 1366px. The production entry points for credential retrieval and long-running watch are not mocked into the coverage percentage.

## Release evidence

- Tested candidates on ports 4791/4792. Observed local snapshot 583,157 bytes and conditional response 304 with 0 body bytes. Verified old reader from `e8ed0330` on 4793, 68 legacy cards. Stopped spare listeners.
- Replaced the checkout's old listener on 4711. Live smoke: 69 cards, 67 roadmap changes across four tracks, two worktrees. Additional roadmap row `8b` explains the difference from the old reader. Both m-0301 roots remain distinct; m-1415 is open. Eight missing parent IDs are reported, not merged.
- Live Langfuse read: one `add-langfuse-observability` test trace, three spans over seven days, no billable generation costs. Real agent participation requires a new cooperating factory session. No cloud deployment.
- Redocly, JS type checking (`tsc --allowJs --checkJs --allowImportingTsExtensions --noEmit --target esnext --module nodenext --skipLibCheck`), explicit ESLint no-undef/no-unused-vars checks and strict OpenSpec validation passed. No root ESLint config. Python audit found no known issues in auditable packages; local workspace packages skipped. npm audit reported 22 existing issues (3 high: @fission-ai/openspec, skills, tar; 18 moderate, 1 low). No dependency manifests changed.
- Self-checks do not substitute for independent code and security review. Those sign-offs and dependency finding disposition remain open.

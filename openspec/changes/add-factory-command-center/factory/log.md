# Factory log: add-factory-command-center

## 1. review-security · security-reviewer · CHANGES_REQUESTED · 2026-12-20T02:55:02Z
Security review: most controls genuinely delivered (gate ledger authority, dispatch-approval + retry budget with no deploy/compensate auto-retry, credential isolation, injection surfaces). One MAJOR (SEC-1): board-ui.mjs:238 binds '::' wildcard (LAN-reachable) instead of loopback; the Host-header check is attacker-controlled — a raw request to the LAN IP with Host: localhost returns 200 + a fresh session token, letting a remote peer post as 'human' and pause/resume/retry runs. Empirically proven on this machine. Existing tests bind 127.0.0.1 so never catch it. One minor (SEC-2): cross-worktree message-id race (wx guards only within one directory).
- Artifacts: openspec/changes/add-factory-command-center/factory/review-security.md
- Issues: review-security-1 (major, devops): SEC-1 loopback bind (m-2355); review-security-2 (minor, devops): SEC-2 message-id race (m-2356)
- Decision: SEC-1 fix dispatched to devops (scripts/board-ui.mjs — no contention with the running pd 7.1 infra work, so parallel is safe). The live dashboard is LAN-reachable until the fix lands — noted to the human. SEC-2 folded into the same dispatch.
## 2. build · devops-engineer · PASS · 2026-12-20T03:03:23Z
SEC-1 fixed (a6377a65): board-ui.mjs binds loopback only (127.0.0.1 + ::1 dual listener) and rejects any non-loopback remoteAddress BEFORE the spoofable Host check — a LAN peer with a spoofed Host now gets 403 (previously 200 + token), empirically proven. SEC-2 fixed (6e725a20): factory-board.mjs serialises cross-worktree message-id allocation via a best-effort lock in the shared git common dir; overstated comment documents the residual race; 12 concurrent posts minted 12 distinct ids. Regression tests staged+verified 3/3 (0e64d47c) — tests/ outside devops write scope, routed to test-engineer (m-2367).
- Artifacts: scripts/board-ui.mjs,scripts/factory-board.mjs,openspec/changes/add-factory-command-center/factory/security-regression.test.mjs
- Issues: build-1 (minor, test-engineer): move security-regression.test.mjs to tests/board/ (m-2367)
- Decision: Both findings fixed + verified. RESTARTING the dashboard on the corrected loopback-only bind now (the running instance is still on the old '::' bind). build-1 routed to the next test-engineer dispatch.

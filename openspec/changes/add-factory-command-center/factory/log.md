# Factory log: add-factory-command-center

## 1. review-security · security-reviewer · CHANGES_REQUESTED · 2026-12-20T02:55:02Z
Security review: most controls genuinely delivered (gate ledger authority, dispatch-approval + retry budget with no deploy/compensate auto-retry, credential isolation, injection surfaces). One MAJOR (SEC-1): board-ui.mjs:238 binds '::' wildcard (LAN-reachable) instead of loopback; the Host-header check is attacker-controlled — a raw request to the LAN IP with Host: localhost returns 200 + a fresh session token, letting a remote peer post as 'human' and pause/resume/retry runs. Empirically proven on this machine. Existing tests bind 127.0.0.1 so never catch it. One minor (SEC-2): cross-worktree message-id race (wx guards only within one directory).
- Artifacts: openspec/changes/add-factory-command-center/factory/review-security.md
- Issues: review-security-1 (major, devops): SEC-1 loopback bind (m-2355); review-security-2 (minor, devops): SEC-2 message-id race (m-2356)
- Decision: SEC-1 fix dispatched to devops (scripts/board-ui.mjs — no contention with the running pd 7.1 infra work, so parallel is safe). The live dashboard is LAN-reachable until the fix lands — noted to the human. SEC-2 folded into the same dispatch.

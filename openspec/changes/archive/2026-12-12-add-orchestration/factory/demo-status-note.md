# Demo status note — proposed replacement (for an in-scope owner)

The deploy stage updated the task 10.2 state, but the demo status note lives in
`docs/demo/add-orchestration.md`, which is **outside the devops-engineer write
scope** (the agent permits `docs/runbooks/*` only). The note at the end of that
file is stale (it still says the smoke is blocked by m-1255). Apply the replacement
below to the trailing `*Status note (...)*` block of `docs/demo/add-orchestration.md`
(tech-writer owns `docs/**`). The authoritative, detailed record is
`factory/deploy-report.md` › "Task 10.2 final re-run — GREEN".

---

*Status note (updated 12-12 late, task 10.2 final re-run): the `Galaxy-dev-
Orchestration` stack and its four additive platform entries are deployed to dev,
and the 10.2 deploy smoke is **GREEN across every leg** (`factory/deploy-report.md`
› "Task 10.2 final re-run — GREEN"; `factory/smoke-10.2-results.json`). **Verified
live:** the guard rails (no-token 401, customer-PM 403 on reads AND commands); the
full **two-site happy chain — all 6 items completed with the coordinator ADVANCE
observed** (the m-1253 three-consumer end-to-end proof and the TM-ORCH-03
hub-completed durable wait); **fallout → operator retry RESUMES the item to
completion** (the LEG3 execution-stamp fix); and the **new control-callback leg** —
a deterministic unknown-operation failure lands the item in fallout with the
execution alive in wait-for-operator, the operator `cancel` action sends a `cancel`
CONTROL CALLBACK on the version-qualified durable-execution resource, and the item
reaches `cancelled` (`control_callback_delivered: true`), proving the SEC-R2-01 /
m-1288 grant end to end. The jeopardy raise/clear live leg is **documented
expected-false**: the stub resolves the wait inline before `jeopardyAfter` and the
hub does not forward `X-Stub-Scenario`, so raise/clear needs the change-#8
slow-timer / never-callback simulator hooks — the mechanism is proven by the
durable local runner (`factory/test-report.md`). Two backend-scoped items remain
OPEN and did not block this run: **m-1292** (a stub→hub completion-callback race
for two concurrent secure-site invokes — it did not recur this run, the two-site
chain completed) and **m-1353** (the coordinator's catalog/upstream 5 s read
timeout — the first order after idle builds its plan in 10+ min; the smoke side is
hardened to absorb it). The stress-mechanics legs (fallout/retry, jeopardy) are
exercised by the durable local runner today; the simulator-driven live matrix lands
with change #8. The three additive infra gaps the first dry-run surfaced
(known-systems vocabulary, upstream audience, plan-item/router env) are fixed and
recorded in `factory/deploy-report.md` (board m-1251/m-1252/m-1254).*
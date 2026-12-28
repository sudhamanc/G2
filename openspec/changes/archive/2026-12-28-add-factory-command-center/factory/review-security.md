# Security review: add-factory-command-center

Reviewer: security-reviewer · 2026-12-28 · mode: review-security (re-review)
Receipt: testRun `d7e48a6a-1798-4077-937b-db14b2f897bd:1` · validationRun `41c3ebf3-aecd-4b79-ad48-f9096b9a3601:1` · implementation digest `556202858b61a8d4d124348da35b1cb856905e029721b893793ac7c7b7218c5c` (verified identical before and after this review via `evidence digest add-factory-command-center`).
Inputs: `factory/threat-model.md`, prior `review-security.md` (2026-12-19), `factory/test-report.md`, `factory/log.md`, `design.md`, and the delivered tooling: `scripts/factory-gate.mjs`, `scripts/board-ui.mjs`, `scripts/factory-board.mjs`, `scripts/factory-log.mjs`, `scripts/board/{control,state,telemetry,activity,plan,rows,metrics,app}.mjs`, `tests/board/security-regression.test.mjs`.

## Verdict

**PASS** — the prior CHANGES_REQUESTED verdict is replaced. SEC-1 (major) and SEC-2 (minor) are fixed, verified in code and empirically by `tests/board/security-regression.test.mjs` (3/3, re-run in this checkout). Every threat-model control is verified as delivered against the current tree. No blocker or major findings. Advisory notes only (below).

## Prior findings — resolution

### SEC-1 — Board UI bound the `::` wildcard (major) → FIXED, verified

- **Fix:** `scripts/board-ui.mjs:258-268` — `serve()` now binds **loopback only**, one listener per address family (`127.0.0.1` + `::1`) sharing the single request handler; the `::` wildcard is never bound. Defense in depth: the handler rejects any request whose `req.socket.remoteAddress` is not loopback (`scripts/board-ui.mjs:19-23,112`) **before** the Host check, so locality is enforced by the peer address, not the attacker-controlled `Host` header. `isLoopback` handles `127.0.0.0/8`, `::1` and the `::ffff:127.0.0.1` IPv4-mapped form, and fails closed on a non-string/empty address.
- **Empirical verification (this review):** `node --test tests/board/security-regression.test.mjs` → **3 passed, 0 failed** (0.99 s, exit 0):
  - a `::`-bound board (the old production bind) returns **403 `Local access only`** to a LAN peer sending a spoofed `Host: localhost:<port>` — no session token minted (the exact prior exploit, now refused);
  - `serve()` binds `127.0.0.1` and `::1` only; both loopback families serve 200; a LAN peer is refused at the socket (ECONNREFUSED);
  - SEC-2: 12 concurrent cross-worktree posts mint 12 distinct ids.
- **Board:** m-2355 raised (major, @devops-engineer), answered (m-2365, commit `a6377a65`), verified and closed by the raiser.

### SEC-2 — Cross-worktree message-id allocation race (minor) → FIXED, verified

- **Fix:** `scripts/factory-board.mjs:129-162` — `withAllocationLock()` wraps scan-and-create (`globalNextId()` + `saveMessageUnique()`) in an atomic `mkdir` lock in the shared git common dir, serialising allocation across worktrees. Best-effort by design: if the lock is unavailable (no git, or contended past a 5 s deadline) allocation proceeds unsynchronised — the documented pre-lock behaviour — and a stale lock (>10 s) is stolen so a crashed holder cannot wedge the board. The `globalNextId()`/`saveMessageUnique()` comments now state the guarantee precisely and document the residual race (two same-id messages in different worktrees, not data loss). The unused `nextId` helper is removed.
- **Board:** m-2356 raised (minor, @devops-engineer), answered (m-2366, commit `6e725a20`), verified and closed by the raiser.

## Threat-model mitigations verified (current tree)

| Threat-model control | Verified | Where / evidence |
|---|---|---|
| Loopback bind | **yes** | SEC-1 fix — `serve()` binds `127.0.0.1` + `::1` only (`board-ui.mjs:266-267`); non-loopback `remoteAddress` refused before the Host check (`:19-23,112`). Regression tests 3/3 re-run in this checkout. |
| Exact host / DNS-rebinding protection | yes | `board-ui.mjs:113-115` exact `host:localPort` match against `localhost`/`127.0.0.1` — sound now that the bind and peer check are loopback-only. |
| No CORS, no framing | yes | No `Access-Control-*` headers; CSP `frame-ancestors 'none'`, `base-uri 'none'`, `form-action 'none'`; `Cross-Origin-Resource-Policy: same-origin`; `X-Content-Type-Options: nosniff` (`board-ui.mjs:119-125`). |
| Random expiring page token | yes | `randomUUID()` per `GET /`, 8 h expiry, in-memory session map, expired tokens swept (`board-ui.mjs:127-133`); token lives in a page `<meta>` and a JS variable — never `localStorage` (localStorage holds only theme + rate estimates, `app.mjs:615,1141,1182-1188`). |
| Same-origin JSON writes; reject missing token and foreign Origin | yes | `board-ui.mjs:138-144`: session required for all `/api/*`; POST requires matching Origin + `application/json`; 32 KB body cap (`:150`). |
| Worktree discovery from git; qualify roots; reject vanished/symlink targets | yes | `state.mjs` (`sources` via `git worktree list`), realpath equality checks ("Unsafe directory"/"Unsafe source"), `board-ui.mjs:24-33` per-component realpath check before joining write paths. |
| Invoke only the trusted CLI with separated arguments and fixed human identity | yes | `board-ui.mjs:59-69` `execFile(process.execPath, [factory-board.mjs, …args])` — no shell, argv array; author hardcoded `'human'`; subject must not start with `--` and is length/NUL-bounded (`:45-55`); kind/route validated server-side. |
| Durable unique request + attempt; atomic transition | yes | `control.mjs:45-78`: requestId is the receipt PK; same requestId + same intent replays the old receipt, different intent → `conflict`; `BEGIN IMMEDIATE` covers capability revision + receipt. (Unchanged since prior review.) |
| Live runner capability; stale runner makes actions unavailable | yes | `control.mjs:7,10` `fresh()` = heartbeat within 60 s; `actions()` returns `[]` when stale/pending/dispatched; rejected requests carry `Runner unavailable` → HTTP 503 (`board-ui.mjs:166-167`). |
| Authenticated confirmation; human operator controls | yes | Browser `confirm()` before sending; receipt `operator: 'human'` hardcoded (`control.mjs:66`); no caller-selected actor identity. |
| Retry budget; no automatic retry of deploy/compensate | yes | `control.mjs:8` `limit()` = test:3, review-security:2, review-code:2, **all other stages (incl. deploy) 0** → retry never offered for deploy; retry requires an explicit human request, consumed once at checkpoint with re-validation. No timer or loop retries anything. |
| Replay a disposable attempt | yes | `factory-gate.mjs:16-24` bounded 15-min watch lease; checkpoint consumption is one-shot. |
| One private ledger per checkout; no authority from a board post | yes | `control.mjs:17-24`: SQLite ledger inside the git common dir `factory-board`, dir mode `0o700`; the gate reads only its own DB — board messages are never consulted for control authority (`board-ui.mjs:91` merges `controls.snapshot()` for display only). |
| Credential disclosure: pinned secret resolved only on server; allowlisted trace fields; redacted errors; no trace payloads to the page | yes | `telemetry.mjs:1` `safe()` allowlist regex + `pk-lf-`/`sk-lf-` exclusion; credentials resolved server-side from Secrets Manager (in-memory only, host pin `us.cloud.langfuse.com`, HTTPS-only, never logged); `fetch` with `redirect: 'error'` to a hard-coded URL (no SSRF surface, `telemetry.mjs:125`); errors without a status are redacted to a generic message (`board-ui.mjs:238`); no API returns keys. |
| Spoofed status: preserve formal verdict and source; never derive control authority from discussion or remote trace | yes | `state.mjs` keeps formal verdicts (`factory/log.md`) separate from board-derived flags and labels inferred activity; the gate ignores board content entirely. |
| Injection surfaces (board UI / CLI) | yes | All untrusted content passes through `esc()` before `innerHTML`. The new `scripts/board/rows.mjs` (test-1 fix) is pure markup: `pill`/`line` escape label/sub/text; `changeLink` passes `esc(title(id))`; `runRow`/`threadRow` route through `line`'s escaping. `app.mjs` wiring (`threadLine`, `runLine`, `changeState`) adds no unescaped interpolation. `activity.mjs` identifier allowlist and `plan.mjs` strict regexes unchanged. No `eval`/`dangerouslySetInnerHTML`. |
| Secrets in repo/logs/events | yes | Targeted grep over this change's files (`scripts/board-ui.mjs`, `scripts/factory-board.mjs`, `scripts/factory-gate.mjs`, `scripts/factory-log.mjs`, `scripts/board/`, `tests/board/`): the only hit is a test fixture's usage-`tokens` counter (`tests/board/activity.test.mjs:12`) — not a credential. No `api_key`/`secret`/`password` literals. |
| IDOR / authorization | n/a→yes | Local single-operator tooling; lifecycle transitions enforced server-side against raiser/owner predicates. No multi-tenant surface. |
| Mass assignment / unsafe deserialization | yes | JSON bodies parsed with `JSON.parse` into a plain object; only known fields are read; no prototype-pollution sinks (`__proto__` keys are never assigned). |

## Advisory notes (non-blocking, no owner action required for this change)

- **Dependency advisories:** `npm audit --omit=dev` (this review, fresh): **0 vulnerabilities** in production dependencies. The full `npm audit` reports 27 pre-existing advisories (2 critical, 5 high, 19 moderate, 1 low — `vitest`, `tinypool`, `@fission-ai/openspec`, `skills`, `tar`, `jsdom`, `parse5`, …), all in dev/test tooling; **no dependency manifest changed by this change**. Disposition remains a repo-level factory/devops concern, not a defect of this change. `pip-audit` (test receipt): 50 packages, 0 known vulnerabilities.
- **SEC-2 residual race:** when the allocation lock is unavailable the pre-lock race remains by design (documented in `factory-board.mjs:81-95`); impact is cosmetic (two same-id messages in different worktrees), not data loss. Acceptable for local tooling.
- **CSP** allows `style-src 'unsafe-inline'` (needed for inline width/left styles); script execution falls back to `default-src 'self'`. Acceptable.
- **Staged duplicate** `openspec/changes/add-factory-command-center/factory/security-regression.test.mjs` remains for maintainer removal (already recorded in the test report's workflow follow-up); the landed copy is `tests/board/security-regression.test.mjs`.

## Checks performed in this review

| Check | Result |
|---|---|
| `evidence digest add-factory-command-center` before review | PASS — `55620285…` matches assignment |
| `node --test tests/board/security-regression.test.mjs` | PASS — 3 passed, 0 failed, 0 skipped (0.99 s, exit 0) |
| SEC-1 fix code walk (`board-ui.mjs` bind + peer check) | PASS — loopback-only dual-family bind; non-loopback refused before Host check |
| SEC-2 fix code walk (`factory-board.mjs` allocation lock) | PASS — atomic mkdir lock in git common dir; residual race documented |
| Threat-model control table re-walked against current tree | PASS — all rows verified (table above) |
| Secrets grep over the change's files | PASS — only a usage-token test fixture |
| `npm audit --omit=dev` | PASS — 0 vulnerabilities (prod deps) |
| `evidence digest add-factory-command-center` after review | PASS — `55620285…` unchanged |

## Board threads

- Resolved (raiser-verified and closed): m-2355 (SEC-1, major), m-2356 (SEC-2, minor).
- Answered in-thread: m-4225 (test-engineer review-request — this verdict).
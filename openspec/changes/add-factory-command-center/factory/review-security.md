# Security review: add-factory-command-center

Reviewer: security-reviewer · 2026-12-19 · mode: review-security
Inputs: `factory/threat-model.md`, `proposal.md`, `design.md`, `factory/test-report.md`, and the delivered tooling: `scripts/factory-gate.mjs`, `scripts/board-ui.mjs`, `scripts/factory-board.mjs`, `scripts/factory-log.mjs`, `scripts/board/{control,state,telemetry,activity,plan,metrics,app}.mjs`, `scripts/board/index.html`.

## Verdict

**CHANGES_REQUESTED** — one major finding (SEC-1). The threat model's "loopback bind" control is not delivered: the production entry point binds the `::` wildcard and the Host-header check is attacker-controlled, so a LAN peer can reach the board and mint a session token (verified empirically, below). Everything else in the threat model is verified as designed. SEC-2 is a minor residual race, listed but not blocking.

## Findings

### SEC-1 — Board UI binds the `::` wildcard, not loopback (major)

- **File:** `scripts/board-ui.mjs:238` (`board().listen(port, '::', …)`), interacting with the Host check at `scripts/board-ui.mjs:100-103`.
- **Threat-model control violated:** "Loopback bind, exact host, no CORS, no framing…" (row 1) and design.md › Local contract: "Serve loopback only".
- **Explanation:** on a dual-stack host, `listen(port, '::')` accepts connections on **every** interface, not just loopback. The Host-header guard compares against `localhost`/`127.0.0.1`, but the `Host` header is fully attacker-controlled — it does not prove the peer is local. The session token is not a barrier either: `GET /` mints a fresh token for any caller that passes the Host check. The Origin check only fires when an `Origin` header is present, and a non-browser client can omit it or set it to the spoofed value.
- **Empirical proof (this machine, spare port 4798):** a raw HTTP request to `http://10.0.0.122:4798/` (LAN IPv4) with `Host: localhost:4798` returned **200 with a fresh session token**. With that token a remote peer can call every API: `POST /api/post` (writes board messages as author `human`), `/api/lifecycle` (thread transitions), `/api/reply`, and `/api/controls` (pause/resume/retry of factory runs).
- **Why the tests missed it:** `tests/board/server.test.mjs:44` and `browser.test.mjs:162` bind `'127.0.0.1'` directly, so the production `'::'` entry point is never exercised.
- **Fix guidance (owner: devops-engineer):** bind loopback only — either listen on `'127.0.0.1'` and `'::1'` (one server per family, or a small dual-listen wrapper), or keep the `'::'` bind but reject any request whose `req.socket.remoteAddress` is not loopback (`127.0.0.0/8`, `::1`, `::ffff:127.0.0.1`). Add a regression test that binds `'::'` and asserts a non-loopback remote peer is refused. Board thread: m-2355.
- **Severity rationale:** exploitation requires network adjacency to the dev machine and the board is a cooperative gate, not a process controller — but the threat model names loopback bind as a *required* control and it is absent, so this blocks PASS.

### SEC-2 — Message-id allocation still races across worktrees (minor)

- **File:** `scripts/factory-board.mjs:98` (`globalNextId`), `scripts/factory-board.mjs:128` (`saveMessageUnique`).
- **Explanation:** `globalNextId()` scans every worktree's message dir for max+1, then `saveMessageUnique()` creates the file with `wx` — but `wx` only prevents collisions *within one directory*. Two concurrent posters in **different** worktrees can both compute the same max (neither sees the other's write yet) and each mint the same `m-NNNN` in their own worktree. The comment at lines 91-96 ("parallel worktrees can never mint the same m-NNNN") overstates the guarantee.
- **Impact:** low. `state.mjs` groups conversations by content digest and retains both sources, so a collision renders as two same-id messages rather than data loss; lifecycle records resolve per source.
- **Fix guidance (owner: devops-engineer):** allocate from a single serialization point (shared git common dir or the gate ledger), or accept and document the residual race and soften the comment. Board thread: m-2356.

## Threat-model mitigations verified

| Threat-model control | Verified | Where / evidence |
|---|---|---|
| Loopback bind | **NO** | SEC-1 — `'::'` wildcard bind, LAN-reachable, Host header spoofable (empirically proven). |
| Exact host / DNS-rebinding protection | yes (conditional) | `board-ui.mjs:100-103` exact `host:port` match — sound *if* the bind were loopback-only; see SEC-1. |
| No CORS, no framing | yes | No `Access-Control-*` headers; CSP `frame-ancestors 'none'`; `Cross-Origin-Resource-Policy: same-origin`; `X-Content-Type-Options: nosniff` (`board-ui.mjs:107-113`). |
| Random expiring page token | yes | `randomUUID()` per `GET /`, 8 h expiry, in-memory session map (`board-ui.mjs:116-121`); token lives in a page `<meta>` and a JS variable — **never** `localStorage` (localStorage holds only theme + rate estimates, `app.mjs:1161,1202-1208`). |
| Same-origin JSON writes; reject missing token and foreign Origin | yes | `board-ui.mjs:126-132`: session required for all `/api/*`; POST requires matching Origin + `application/json`; 32 KB body cap (`:138`). |
| Worktree discovery from git; qualify roots; reject vanished/symlink targets | yes | `state.mjs:12-22` (`sources` via `git worktree list`), `state.mjs:192,205` realpath equality ("Unsafe directory"/"Unsafe source"), `board-ui.mjs:19-25` per-component realpath check before joining write paths. |
| Invoke only the trusted CLI with separated arguments and fixed human identity | yes | `board-ui.mjs:52-55` `execFile(process.execPath, [factory-board.mjs, …args])` — no shell, argv array; author hardcoded `'human'` (`:34-35,47`); subject must not start with `--` (`:42`); kind/change/action validated against server-side data (`:31-33,38,48`). |
| Durable unique request + attempt; atomic transition | yes | `control.mjs:45-78`: requestId is the receipt PK; same requestId + same intent returns the old receipt (idempotent replay), different intent → `conflict`; `BEGIN IMMEDIATE` transaction covers capability revision + receipt (`:34-44`). |
| Live runner capability; stale runner makes actions unavailable | yes | `control.mjs:7,10` `fresh()` = heartbeat within 60 s; `actions()` returns `[]` when stale/pending/dispatched; rejected requests carry reason `Runner unavailable` → HTTP 503 (`board-ui.mjs:154-155`). |
| Authenticated confirmation; human operator controls | yes | Browser `confirm()` before sending (`app.mjs:1189`); receipt `operator: 'human'` hardcoded (`control.mjs:66`); no caller-selected actor identity anywhere (design constraint met). |
| Retry budget; no automatic retry of deploy/compensate | yes | `control.mjs:8` `limit()` = test:3, review-security:2, review-code:2, **all other stages (incl. deploy) 0** → retry never offered for deploy; retry requires an explicit human request, is consumed once at checkpoint with re-validation (`:97-117`, `Expired capability` on revision drift), and `dispatched` requires the matching run+attempt (`:118-124`). No timer or loop retries anything. |
| Replay a disposable attempt | yes | `factory-gate.mjs:16-24` bounded 15-min watch lease; checkpoint consumption is one-shot (`delete r.pending`). |
| One private ledger per checkout; no authority from a board post | yes | `control.mjs:17-24`: SQLite ledger inside `git rev-parse --absolute-git-dir`/`factory-board`, dir mode `0o700`; the gate reads only its own DB — board messages are never consulted for control authority (`board-ui.mjs:83` merges `controls.snapshot()` for *display* only). |
| Credential disclosure: pinned secret resolved only on server; allowlisted trace fields; redacted errors; no trace payloads to the page | yes | `telemetry.mjs:1` `safe()` allowlist regex + `pk-lf-`/`sk-lf-` exclusion; `:113-129` credentials resolved server-side from Secrets Manager (`credentials.ts` — in-memory only, host pin `us.cloud.langfuse.com`, HTTPS-only, never logged); `fetch` with `redirect: 'error'` to a hard-coded URL (no SSRF surface); errors without a status are redacted to a generic message (`board-ui.mjs:226`); no API returns keys. |
| Spoofed status: preserve formal verdict and source; never derive control authority from discussion or remote trace | yes | `state.mjs` keeps `entries` (formal verdicts from `factory/log.md`) separate from board-derived `derived`/`factoryLast` flags and labels inferred activity (`app.mjs:414` "Inferred activity · verify log"); the gate ignores board content entirely. |
| Injection surfaces (board UI / CLI) | yes | All untrusted content (message bodies, subjects, authors, trace names, session fields) passes through `esc()` in `app.mjs` before `innerHTML`; no `dangerouslySetInnerHTML`/`eval`; `activity.mjs:9,48-50` identifier allowlist for session fields; `plan.mjs` validates roadmap rows/refs with strict regexes. |
| Secrets in repo/logs/events | yes | Targeted grep over the changed scripts: no `api_key`/`secret`/`password`/`token` literals (only the session-token variable and the Langfuse key *references* resolved at runtime). |
| IDOR / authorization | n/a→yes | Local single-operator tooling; lifecycle transitions are enforced server-side against raiser/owner predicates (`state.mjs:31-43`, `board-ui.mjs:33` → 403). No multi-tenant surface exists. |

## Other observations (non-blocking)

- **Dependency audits:** `factory/test-report.md` records 22 pre-existing npm audit issues (3 high: `@fission-ai/openspec`, `skills`, `tar`) with **no dependency manifests changed by this change**. Disposition of those advisories remains open at the repo level (factory/devops), not a defect of this change.
- **CSP** allows `style-src 'unsafe-inline'` (needed for the inline width/left styles in `bar()`/`rail()`); script execution falls back to `default-src 'self'`. Acceptable.
- **`factory-gate.mjs` / `factory-log.mjs`:** argv validated against `^[a-z0-9][a-z0-9_-]{0,119}$` before use; `execFileSync`/`execFile` with argument arrays only; no shell interpolation. Clean.

## Board threads

- Raised: m-2355 (SEC-1, major, @devops-engineer), m-2356 (SEC-2, minor, @devops-engineer).
- Acked + answered in-thread (out of this handoff's scope, other changes): m-1877, m-2011.

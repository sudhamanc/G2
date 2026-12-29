# Demo: add-factory-command-center — one evidence-backed command center

**~5 minutes.** The shared project-CLI dashboard at http://localhost:4711 is the single
local entry point for delivery. It projects roadmaps, change logs, board threads and the
coordinator's gate ledger into one interpretation, and reads Langfuse factory traces when
credentials resolve. Its control ledger is `.factory/state/`; the legacy
`board:ui` / `<gitdir>/factory-board` is not started alongside it.

Demo story (proposal): follow intake routing from the deploy PASS to the outstanding
verification and its trace; explore what a delivery delay would move; pause a disposable
run, observe acknowledgement, resume, and verify a single retry in the audit history.

This is a local-only change: no product component, TMF API, event, simulator, agent or
cloud deployment is involved. The dashboard emits no TMF events.

## Setup (before the demo)

No simulator scenario or seed data is needed. The dashboard reads the checkout's existing
roadmaps (`docs/roadmap/*.md`), change logs (`openspec/changes/**/factory/log.md`),
`.opencode/board/messages/` and the coordinator's ignored `.factory/state/`.

1. From the **coordinator checkout**, install the pinned Factory once and verify it:

   ```bash
   npm ci --prefix .factory --ignore-scripts
   node .factory/verify.mjs
   # → {"roles":14,"generated":31,…,"nestedReplies":10,…,"telemetry":"synthetic checks passed"}
   ```

   A feature worktree mid-change has change-scoped agent files, so `verify.mjs` reports
   `requires neutral sync` there; run the dashboard and the demo from the coordinator.

2. Start the shared dashboard from the coordinator and open http://localhost:4711:

   ```bash
   node .factory/node_modules/software-factory/bin/software-factory.mjs dashboard
   # Galaxy 2.0 · Factory · http://localhost:4711
   ```

   If 4711 is already served by the shared dashboard, reuse it. If another process holds
   the port, check its PID, working directory and command
   (`lsof -nP -iTCP:4711 -sTCP:LISTEN`) and start the dashboard with `--port 4791`. Never
   start `npm run board:ui` or `scripts/board-ui.mjs` alongside the shared dashboard.

3. In a second terminal at the same checkout, define the CLI and the disposable run for
   step 3:

   ```bash
   sf() { node .factory/node_modules/software-factory/bin/software-factory.mjs "$@"; }
   RUN=$(uuidgen | tr 'A-Z' 'a-z')
   sf gate start "$RUN" add-factory-command-center test test-engineer 6.2
   # → {"run":"…","change":"add-factory-command-center","stage":"test",
   #    "agent":"test-engineer","assigned":"6.2","state":"running","revision":1,"attempt":1,…}
   ```

   A run stays fresh for 60 seconds. If its row later shows **Stale**, run
   `sf gate checkpoint "$RUN"` to renew its heartbeat. Complete it at the end with
   `sf gate complete "$RUN"` to release its assignment slot.

Langfuse traces are optional for the views. When wanted, install the existing
[factory tracing plugin dependencies](../../.opencode/plugins/galaxy-factory-tracing/README.md)
and log in with `aws login --profile aws-toolkit`; the server reads the existing
`galaxy/langfuse` secret in `us-east-2` (no browser keys).

## Steps and expected results

### 1. Deploy PASS to pending verification, and its trace (1:15)

1. Open http://localhost:4711. **Overview** opens at `#overview`.

   **Expected:** heading *Delivery overview*; *Needs attention* lists human requests and
   blocked changes; *Work in progress · N active runners*; *Roadmap progress* with one
   lane per roadmap and an **Outside roadmaps** link; *Recent threads*; and the two jump
   lines *What controls the finish date?* and *Factory performance*.

2. Press `/` (the shortcut sets `#search`) and type `intake routing`.

   **Expected:** *Search workspace* lists **Intake routing and agreement**. Open it
   (`#change/add-intake-routing-and-agreement`). Its header carries the change title,
   state pill, roadmap name and tabs **Summary**, **Dependencies**, **History**,
   **Evidence**, **Traces**.

3. Open **History**.

   **Expected:** stage reports newest first. The deploy gate reads
   `deploy · devops-engineer · PASS` (logged 2026-12-13T04:28:15Z; preceded by the
   earlier `deploy · CHANGES_REQUESTED` and `deploy · tech-writer · PASS` rows). Live
   evidence has advanced since: `test · test-engineer · PASS` (2026-12-13T06:41:36Z)
   and `archive · factory · PASS` (2026-12-13T06:43Z) now follow it, so the card shows
   **Archived**. The deploy verdict stays visible as the last deploy gate result.

4. Open **Evidence**.

   **Expected:** *Related threads* includes m-1439,
   *add-intake-routing-and-agreement: deploy gate PASS (smoke 4/4) — final test round for
   deploy-7, then archive* — a factory status requesting a test round, not a completed
   test. Compare it with the test row in History: a request is not a verdict.

   **The pending-verification rule:** when such a final-test request is the newest record
   of a change that is not archived, the card shows the amber **Verifying** pill with next
   action **Collect final test report**. The shared Factory pins it: `cd
   .factory/node_modules/software-factory && node --test test/state.test.mjs` → 5 passed,
   including `Verification follows deployment` (its `test/intake.json` is the same
   deploy-PASS + final-test-request fixture as `tests/board/intake.json`). On this
   checkout the live record already shows the later test PASS, so the same page
   demonstrates that live evidence advanced.

5. Follow the trace: click the `deploy` row in History (it opens
   `#change/add-intake-routing-and-agreement/traces?stage=deploy`, with a `deploy` pill),
   or open the **Traces** tab. Choose **Period** = 30 days.

   **Expected (credentials valid):** *Factory traces* lists each trace group as
   `<change> · <stage> — N observations · date` with its spend pill. Open a row: the
   *Langfuse trace explorer* shows **Observation waterfall** (stage → agent → tool),
   *Observed span*, *Input*, *Output*, *Cost USD*, and *Reported session usage* where a
   generation snapshot carries it.

   **Expected (credentials unavailable — observed 2026-12-28):** the page says
   *Langfuse unavailable. Local evidence is still available.* and the dashboard's
   `/api/traces` answers `503`. Run `aws login --profile aws-toolkit` and reload.

   **Reader provenance:** only traces tagged `source=factory` and `project=galaxy-2-0` are
   read — eight pages of 500 observations, cached for one minute, partial windows
   labelled. The 2026-12-13 intake-routing traces predate the project tag; inspect those
   in the existing Langfuse project or the legacy board. A missing historical trace does
   not mean a run was lost.

### 2. What-if forecast — what a delay would move (1:00)

1. From Overview click *What controls the finish date?* (or open **Project plan →
   Critical path**, `#plan/critical`).

   **Expected:** tabs **Roadmaps**, **Timeline**, **Critical path**, **Forecast**,
   **Outside roadmaps**. *Longest remaining chain · 12 days* lists the chain: Refresh
   architecture brief → Galaxy copilot supervisor → Catalog design agent → Agent runtime
   and mcp gateway → Wire walking skeleton demo → Vertical slice ui. *Blue marks a
   critical path. Select a bar to inspect dependencies.*

2. Open **Forecast**.

   **Expected controls:** *Days / change* = 2, *Changes / week* = 5, *Delay* = Factory
   command center (the first active change), *Extra days* = 0. **Expected result:**
   *Modeled* 40, *Path* 12d, *Capacity* 40d, *Earliest* 40d; *Earliest modeled finish* =
   **2/22/2027**, opened by *Capacity sets the lower bound.* The note reads *What-if ·
   parallel starts, five-day weeks, uniform durations. 0 unresolved changes excluded.
   These are lower bounds for the modeled subset, not delivery dates.*

3. Ask: a 5-day slip on the final step would move what? Change **Changes / week** to
   `15`, then set **Delay** to `Vertical slice ui` and **Extra days** to `5`.

   **Expected:** with capacity 15 alone, Capacity 14d and Earliest 14d (1/15/2027) while
   Path stays 12d. With the 5-day delay added, Path 17d, Capacity 14d, Earliest 17d →
   **1/20/2027**, and the explanation switches to *Dependency chain sets the lower
   bound.* Direct link:
   `http://localhost:4711/#plan/forecast?days=2&capacity=15&target=add-vertical-slice-ui&delay=5`.

4. Optional: select a bar to open **Dependencies** (`#change/add-vertical-slice-ui/dependencies`)
   and show *Prerequisites* and *Downstream*. In **Project plan → Outside roadmaps**, show
   the four changes outside every roadmap (72 cards = 68 roadmap changes + 4 outside),
   which explains why Kanban and roadmap totals differ.

   **Expected:** recorded stage timestamps never change; only the what-if weekdays from
   today recompute. *Earliest* is the larger of the dependency path and remaining work
   divided by weekly throughput (five-day weeks); unresolved changes are excluded and
   labelled.

### 3. Pause, acknowledgement, resume, and one audited retry (1:45)

Use the disposable `RUN` started in setup (start it just before this step).

1. In the dashboard open **Agents** → box **Runner activity**.

   **Expected:** newest row **Factory command center · test-engineer** with the `running`
   pill and subtext `change/add-factory-command-center · test · attempt 1 · <date>`.
   Click it (`#run/<RUN>`): heading *Test engineer*, box **Attempt 1 · test** with the
   button **Pause**, a link to the change, and an **Operator log** with no receipts yet.

2. Click **Pause**. The dialog reads *Pause add-factory-command-center / test attempt 1 at
   the next safe boundary?* Accept it.

   **Expected:** the box shows **Awaiting acknowledgement**; the pill still reads
   `running` and no other action is offered. A requested action is not a verdict.

3. In the second terminal, the cooperating runner reaches its checkpoint:

   ```bash
   sf gate checkpoint "$RUN"
   # → {"run":"…","state":"paused","revision":2,…}
   ```

   Wait for the four-second poll or reload.

   **Expected:** pill `paused`, button **Resume**, and **Operator log** shows
   `human · pause · add-factory-command-center` with subtext
   `date · attempt 1 · <request-id>` and pill **acknowledged**. **History** with
   Record = **Operator** shows the same receipt.

4. Click **Resume**; confirm *Resume add-factory-command-center / test attempt 1 at the
   next safe boundary?* → **Awaiting acknowledgement**. Acknowledge:

   ```bash
   sf gate checkpoint "$RUN"
   # → {"run":"…","state":"running","revision":3,…}
   ```

   **Expected:** pill `running`, **Pause** offered again, the resume receipt
   **acknowledged**.

5. Fail the attempt and make one retry eligible:

   ```bash
   sf gate failed "$RUN"
   # → {"run":"…","state":"failed","revision":4,"attempt":1,…}
   ```

   Refresh. **Expected:** pill `failed`, button **Retry** — the test stage budget is 3
   (review stages 2; a failed deploy run never offers Retry). If the row shows **Stale**
   after 60 seconds, run `sf gate checkpoint "$RUN"` and reload.

6. Click **Retry**; confirm *Retry add-factory-command-center / test attempt 1 at the next
   safe boundary?* → **Awaiting acknowledgement**. The runner consumes the hold and
   receives its dispatch:

   ```bash
   sf gate checkpoint "$RUN"
   # → {"run":"…","state":"running","attempt":2,"revision":5,"dispatch":"<uuid>",…}
   sf gate dispatched "$RUN" <dispatch-uuid-from-the-checkpoint-output>
   ```

   **Expected:** run page shows **Attempt 2 · test**; **Operator log** shows
   `human · retry · add-factory-command-center` with subtext
   `date · attempt 1 · <RUN>:2` and pill **dispatched**; History (Record = Operator)
   matches. Exactly one new attempt exists — at attempt 2 the page offers only **Pause**,
   and any other control request is refused (`409`, *Stale or ineligible action*).

7. Close the drill:

   ```bash
   sf gate complete "$RUN"
   # → {"run":"…","state":"complete",…}
   ```

   **Expected:** the row leaves **Runner activity** (complete runs are not listed), while
   the receipts stay in the Operator log and History; `#run/<RUN>` still opens with the
   audit. Do not delete `.factory/state/controls.sqlite` to clear holds or history.

## Talking points

- **One interpretation from evidence.** Roadmaps, factory logs, board threads, the
  coordinator's gate ledger and optional Langfuse traces are projected into one revision.
  A formal verdict is kept apart from requests, assignments and what-if projections;
  unchanged reads answer `304` with no body.
- **Cooperative controls, not process signals.** Pause, Resume and Retry are confirmed in
  the browser (same-origin, short-lived page session, no CORS), persisted as durable
  receipts in the coordinator's `.factory/state/controls.sqlite`, and applied by the
  runner at its next checkpoint. Requested, acknowledged and dispatched are distinct
  states; retry reserves one new attempt for an eligible test or review and is never
  offered for a deployment; a stale runner makes actions unavailable; audit history
  survives completion and restart.
- **One entry point at localhost:4711.** The shared project-CLI dashboard with
  `.factory/state/` as the control ledger is the daily entry point. The legacy
  `board:ui` / `<gitdir>/factory-board` is for historical inspection only and is never
  run alongside. The dashboard emits no TMF events and needs no cloud deployment.
- **Trace boundaries.** The existing Galaxy tracing plugin is the only trace producer;
  new segments add `project=galaxy-2-0` to the existing stage tags. The shared reader is
  limited to `source=factory` + `project=galaxy-2-0` (eight pages of 500 observations,
  one-minute cache), resolves `galaxy/langfuse` server-side with the `aws-toolkit`
  profile, and labels partial or missing data rather than inventing zeroes. Older
  untagged traces stay in the existing Langfuse project.
- **Forecasts are scenarios, not commitments.** Five-day weeks, uniform durations,
  unresolved changes excluded; the earliest modeled finish is the larger of the
  dependency path and remaining work divided by weekly throughput. Recorded history never
  moves.
- **Scope discipline.** This local-only change adds no TMF API, event, product component,
  agent or simulator, and preserves the existing `factory-observability` trace contract
  (tracing ADRs `0016-langfuse-cloud-agent-observability` and
  `0017-agent-tracing-foundation-and-factory-plugin`). Verification on 2026-12-28:
  `node --test --experimental-test-coverage tests/board/*.test.mjs` — 13 passed, 91.69%
  line coverage.

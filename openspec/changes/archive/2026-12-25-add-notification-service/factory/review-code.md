# Code review: add-notification-service (re-review after RC-1 contract fix)

- **Verdict: PASS** — no blocker, no major; RC-1 (major) verified fixed and closed. RC-2…RC-8 carried as advisory minors/nits; RC-3 has a recorded design decision with an outstanding implementation follow-up (advisory).
- **Reviewer:** code-reviewer · **Date:** 2026-12-25
- **Run:** `d83b036d-99e9-4fa7-86db-53b9ef02178e` · attempt 1 · stage `review-code`
- **Implementation digest (verified):** `68ec3f9d44b7d89eee68971268f27ad7457fc81b0902199fa56e814e2dd35e62` (evidence digest identical before and after this review; matches the director's digest)
- **Test receipt:** `e36fc5cf-143f-45b8-8969-f1cee13e0dec:1`
- **Worktree:** `change/add-notification-service` @ `622d29e7`; the delivered implementation plus all post-cutover fixes are carried in the working tree; this review wrote only this file.
- **Inputs:** `specs/notifications/spec.md` (revised, 30 scenarios), `proposal.md`, `design.md`, `contracts/openapi/notifications.yaml`, `contracts/openapi/simulators/email-capture.yaml`, `contracts/asyncapi/notifications.yaml`, `tasks.md`, `factory/test-report.md`, `factory/threat-model.md`, `factory/review-security.md` (PASS), prior `factory/review-code.md` (digest `102cc749…`), board threads `m-2810`, `m-2809`, `m-2814`, `m-2816`, `m-2824` and the earlier answered handoffs (`m-2661`, `m-2677`, `m-2695`, `m-2706`, `m-2713`, `m-2764`, `m-2784`, `m-2801`).

## Summary

This is the full re-review of the change after the RC-1 fix. Verified state:

- **Scope of change since the prior review (digest `102cc749…` → `68ec3f9d…`):**
  only `contracts/asyncapi/notifications.yaml` changed among implementation files
  (two operation-message refs, `:119` and `:135`, now channel-scoped;
  `git diff -p` shows exactly those two lines) and the factory record
  `factory/test-report.md` was refreshed. A file-mtime sweep of
  `services/`, `packages/`, `simulators/`, `contracts/`, `infra/`, `scripts/`,
  `tests/`, `docs/` shows no other implementation file touched after the prior
  review (2026-12-25 20:44 UTC). No runtime or code change.
- **RC-1 verified fixed:** fresh runs in the assigned checkout —
  `@asyncapi/cli validate contracts/asyncapi/notifications.yaml` exits **0**
  (0 errors, 0 warnings, 1 info `asyncapi-latest-version`),
  `openspec validate add-notification-service --strict` is **valid** (exit 0),
  `@redocly/cli lint` of both notifications OpenAPI contracts is **valid**
  (exit 0). Thread `m-2810` replied (`m-2830`), verified and **closed**.
- **RC-3 (advisory):** design decision recorded by technical-designer (`m-2820`
  in `m-2809`): 401/403 from an upstream resolution read is source-down
  (`ResolutionSourceDownError`), 404 and other not-found 4xx stay resolution
  outcomes. The code has not changed (`resolution.py:172-175` still returns
  `None` for every 4xx with the misleading comment on `:174`); the
  implementation + design.md follow-up is carried as an advisory minor and
  posted as `m-2832` (backend-developer code+pins, technical-designer
  design.md). Thread `m-2809` replied (`m-2831`), verified and **closed** on
  the decision.
- **RC-4 / RC-8 (advisory):** partially addressed in the refreshed test report —
  the dev-confirmation sentence is corrected (10 rows have no dev leg: 3, 5, 6,
  8, 11, 15, 27, 28, 29, 30; they rely on unit/contract/security tests) and the
  warning counts are recorded in § Suites. The hub-listener real-AWS event leg
  (RC-4) and the harness stub-context fix (RC-8) are accepted as deferred
  advisories (replies `m-2823`, `m-2825`).
- **RC-2, RC-5, RC-6, RC-7 remain open advisories** — confirmed still present on
  the current tree: `resolution.py:_headers` sends no `traceparent`
  (`test_resolution.py:351` still asserts only `client.calls`); the stale
  at-risk comment is at `infra/lib/notifications-stack.ts:652`; the hyphenated
  `order-operations` fixtures/comment remain in `test_resolution.py` and
  `test_router.py:155`; `services/notifications/README.md:414` still says 252.
- **Report accuracy:** the test report's suite counts, coverage figures
  (`notifications` 88 % — 2429 stmts / 287 miss — and `email_capture_simulator`
  94 %), warning counts and 30/30 traceability matrix match my fresh runs. The
  real-AWS suite was not re-run for the contract-only fix and the report says
  so honestly, retaining the prior 13/13 dev-leg results.
- **Fresh verification:** all local suites re-ran green in the assigned checkout
  (see Checks); generated client is byte-identical to `openapi-typescript`
  output from the current contract.

## Findings

### RC-1 — RESOLVED (verified fixed, thread `m-2810` closed) — AsyncAPI contract validation gate

- **File:** `contracts/asyncapi/notifications.yaml:119`, `:135`
- **Fix applied:** operation message refs are now channel-scoped
  (`#/channels/notificationCreate/messages/NotificationCreateEvent`,
  `#/channels/notificationStateChange/messages/NotificationStateChangeEvent`),
  matching `project-management.yaml` / `product-ordering.yaml`. Diff is two
  lines, no semantic change.
- **Verification:** `npx --yes @asyncapi/cli validate
  contracts/asyncapi/notifications.yaml` → exit 0 (0 errors, 0 warnings, 1 info
  version note); `npx openspec validate add-notification-service --strict` →
  valid (exit 0); Redocly lint of both OpenAPI contracts → valid (exit 0).
  No longer a finding.

### RC-2 (minor, advisory, owner: backend-developer) — `traceparent` is not propagated; docstring and test claim it is

- **File:** `services/notifications/src/notifications/resolution.py:95-104`,
  `:126-135`; `services/notifications/tests/test_resolution.py:351-362`
- **Problem (unchanged since prior review):** `UpstreamClient._headers` sends
  `Authorization`, `Accept` and `X-Correlation-Id` only. The class docstring
  (`:101-104`) and design › Recipient resolution call chain (`design.md:1296-1298`)
  and task 5.2 state "`X-Correlation-Id` + `traceparent` propagated on every
  call" — `traceparent` is never sent. The test named
  `test_correlation_and_traceparent_propagation` still asserts only
  `assert client.calls`; the real-header assertion
  (`test_upstream_client_sends_correlation_header`) checks only
  `X-Correlation-Id` and `Authorization`.
- **Why it matters:** `AGENTS.md` §8.5 requires `X-Correlation-Id` and
  `traceparent` propagation on HTTP calls; without it the project-management /
  identity-access downstream traces are not linked to the notifications
  execution, and the test name/docstring overstate coverage.
- **Suggested fix:** add the W3C `traceparent` header in `_headers` and pin it
  in a test that inspects `headers_seen`; or align design.md/task 5.2 and rename
  the test. Advisory; board message `m-2812`.

### RC-3 (minor, advisory, owner: backend-developer + technical-designer) — 401/403 from an upstream is swallowed as "no one" despite the code's own comment

- **File:** `services/notifications/src/notifications/resolution.py:172-175`
- **Problem:** `if 400 <= status < 500: return None` classifies every 4xx as a
  resolution outcome while the next line's comment says "5xx / 3xx / 401-403
  (own-token misconfiguration): down." A 401/403 from identity-access or
  product-ordering (the component's own M2M token/audience/Cedar read
  misconfigured) therefore records a misleading unresolved row and **acks** the
  event instead of failing the message to SQS redelivery/DLQ. Design D4 said
  generically "a source answering 4xx is a resolution outcome"; the m-2704 pins
  cover 404 and 503 only.
- **Design decision (m-2820, thread `m-2809` closed):** 401/403 is source-down
  (`ResolutionSourceDownError`); 404 and other not-found 4xx stay resolution
  outcomes. Task 8.4 wiring is delivered, so the interim 401-as-outcome
  paragraph in design.md is no longer the operating mode.
- **Why it matters:** a broken M2M read grant after a deploy would look like
  "data absent" in the unresolved list rather than an outage, and events would
  be acked with nothing delivered.
- **Outstanding follow-up (advisory, not landed at this digest):**
  (1) `resolution.py` classify 401/403 as `ResolutionSourceDownError` before the
  4xx branch and remove the misleading comment; (2) unit pins for 401 and 403
  (m-2704 style); (3) technical-designer aligns design.md D4
  (`~1313-1321`) and drops/corrects the interim 401 paragraph
  (`~1334-1338`). Advisory message `m-2832`.

### RC-4 (minor, advisory, owner: test-engineer) — missing hub-listener dev leg (report wording corrected)

- **File:** `tests/integration/test_notifications_dev.py` (whole suite);
  `openspec/changes/add-notification-service/factory/test-report.md`
- **Problem:** task 9.3 lists a hub-listener event leg (one
  `NotificationCreateEvent` per created notification, one
  `NotificationStateChangeEvent` on read) and the delivered suite has 13 legs,
  none reading the bus for notification events. The report sentence claiming
  every scenario has a dev confirmation was contradicted by its own matrix.
- **Disposition this round:** the report wording is corrected (10 rows have no
  dev leg: 3, 5, 6, 8, 11, 15, 27, 28, 29, 30; they rely on unit, contract and
  security tests, which are the authoritative oracle). The hub-listener
  real-AWS leg is deferred as an accepted advisory follow-up (needs a dev run
  and a test listener registration on the shared hub). R8 remains covered at
  outbox-row level by unit `test_events.py` and security
  `test_v3_announced_payloads_carry_no_email_field`; the connected-view half is
  normative for the owning UI change. Advisory (`m-2814`; reply `m-2823`).

### RC-5 (nit, advisory, owner: devops-engineer) — stale at-risk comment in the notifications stack

- **File:** `infra/lib/notifications-stack.ts:652`
- **Problem (unchanged):** the seed block comment still says "The at-risk rule
  ships `enabled: false` until add-four-date-model", while `seed.py` ships it
  enabled and design/README/contract were updated.
- **Suggested fix:** "all six seed rules ship enabled, including at-risk on
  `PlanItemAtRiskRaisedEvent`; producer ownership remains with
  `add-four-date-model`". Advisory; board message `m-2811`.

### RC-6 (nit, advisory, owner: backend-developer) — stale comment in `notify.py`; hyphenated role name left in test fixtures

- **File:** `services/notifications/src/notifications/notify.py:369-371`;
  `services/notifications/tests/test_resolution.py:166,192,205,215,334,341`;
  `services/notifications/tests/test_router.py:155`
- **Problem (unchanged):** the lazy-transport comment still says the sweep
  Lambda carries no email-transport env (after m-2779 it carries the four
  email vars and the design says so). The resolution/router test fixtures and
  one comment still use the pre-decision hyphenated `order-operations` role
  name — fake identity data, not user-visible, but leftover m-2726 drift.
- **Suggested fix:** reword the comment (lazy resolution still valuable for
  in-app-only batches and rule types without email); align the fixture role
  name to `orderOperations`. Advisory; board message `m-2813`.

### RC-7 (nit, advisory, owner: tech-writer) — README unit-test count is stale

- **File:** `services/notifications/README.md:414`
- **Problem (unchanged):** the command comment says "unit tests — 252"; the
  current suite is **255** passed.
- **Suggested fix:** update the count to 255 (or drop the brittle count).
  Advisory; board message `m-2815`.

### RC-8 (nit, advisory, owner: test-engineer) — test output carries warnings (counts now recorded)

- **File:** `tests/contract/notifications_wsgi.py`,
  `tests/security/test_notifications_security.py`,
  `services/notifications/tests/**`, `services/project-management/tests/**`,
  `tests/contract/test_project_management_contract.py`
- **Problem:** my fresh re-runs confirm: notifications unit 255 passed /
  **38 warnings**; email-capture 22 / **1 warning**; notifications contract 57 /
  **218 warnings**; security 19 / **3 warnings**; project-management unit 787 /
  **159 warnings**. The dominant warning is Powertools
  `UserWarning: Couldn't determine the remaining time left. Did you call
  register_lambda_context on IdempotencyConfig?` (test harnesses pass `None`
  as the Lambda context; production `tmf_handler` registers it — harness-only),
  plus project-management Metrics `Dimension 'entry' has already been added`.
- **Disposition this round:** the warning counts are now recorded in the test
  report § Suites; the harness stub-context fix (pass a stub invocation
  context / register a stubbed `IdempotencyConfig`, remove per-test
  `add_dimension`) is deferred as an accepted advisory. Advisory (`m-2816`;
  reply `m-2825`).

## What was done well

- RC-1 was fixed with the minimal, exactly-scoped change (two ref lines,
  channel-scoped form matching the rest of the repo), verified against the
  documented validators and with no contract semantics or runtime change.
- Handling of the RC-3 objection: technical-designer recorded a clear,
  reasoned design decision (401/403 as source-down, 404 stays outcome) with the
  follow-up owners named, rather than silently leaving the code/comment
  conflict in place.
- The test report was refreshed honestly at the new digest: RC-1 evidence
  matches my independent runs, the dev-confirmation overstatement was corrected
  rather than papered over, warning counts were added (RC-8), and the 30/30
  traceability matrix was retained with accurate coverage figures (88 % /
  2429 stmts / 287 miss verified by a fresh run).
- The rest of the change (m-2674 directory-provider seam, m-2704 `HTTPError`
  handling, m-2757/m-2779 email env + scoped capture grant, m-2758 owner
  optional/clear, m-2778 lazy transport resolution, m-2726 spec alignment) was
  reviewed in the prior round at digest `102cc749…` and is unchanged here;
  fresh regression runs confirm it is still green.

## Checks performed (this assignment, in the assigned checkout)

| Check | Result |
|---|---|
| `evidence digest add-notification-service` before / after | `68ec3f9d…5e62` both times (matches assignment) |
| Scope of change since prior review (`git diff -p contracts/asyncapi/notifications.yaml`; mtime sweep of implementation trees after 2026-12-25 20:44:10 UTC) | only `contracts/asyncapi/notifications.yaml`, 2 lines (`:119`, `:135`); no runtime/code change |
| `npx --yes @asyncapi/cli validate contracts/asyncapi/notifications.yaml` | **PASS** — exit 0 (0 errors, 0 warnings, 1 info `asyncapi-latest-version`) |
| `npx openspec validate add-notification-service --strict` | **PASS** — valid (exit 0) |
| `npx --yes @redocly/cli lint contracts/openapi/notifications.yaml contracts/openapi/simulators/email-capture.yaml` | **PASS** — valid (exit 0) |
| `cd services/notifications && uv run pytest -q --cov=notifications` | 255 passed, 38 warnings; coverage 88 % (2429 stmts / 287 miss) |
| `uv run pytest simulators/email-capture/tests -q --cov=email_capture_simulator` | 22 passed, 1 warning; coverage 94 % |
| `uv run --with schemathesis pytest tests/contract/test_notifications_contract.py tests/contract/test_notifications_email_capture_contract.py -q` | 57 passed, 218 warnings |
| `uv run pytest tests/security/test_notifications_security.py -q` | 19 passed, 3 warnings |
| `uv run pytest services/project-management/tests -q` | 787 passed, 159 warnings |
| `cd infra && npx jest test/notifications-stack.test.ts` | 19 passed |
| Generated client parity: `openapi-typescript contracts/openapi/notifications.yaml` → diff vs `packages/api-clients/src/generated/notifications.ts` | identical (no diff) |
| `npm run typecheck --workspace @galaxy/api-clients` | clean |
| Advisory re-confirmation (grep): `traceparent` absent in `resolution.py`; `enabled: false` at `infra/lib/notifications-stack.ts:652`; `order-operations` in `test_resolution.py` / `test_router.py:155`; README count 252 | present — RC-2, RC-5, RC-6, RC-7 still open as expected |

## Observations (not findings)

- **O-1 (known residual, tracked m-2712):** the email-capture simulator's
  in-memory store is Lambda-container-racy. The prior real-AWS suite was 12
  passed / 1 failed / 0 skipped; the single failure is that captured-email miss
  and the single-leg retry passed (13/13 legs have a passing run). The
  test-side retry/poll mitigation is honest and reported; the durable
  simulator-persistence fix stays with `backend-developer` and is outside this
  change's scope.
- **O-2 (announcement latency):** the consumer and sweep publish their
  `NotificationCreateEvent` outbox rows immediately after commit, but the API's
  mark-read/resend state-change outbox rows and the sweep's email-delivery
  state-change rows are published only by the component-local outbox-recovery
  mode (`rate(1 minute)`, delay 60 s), i.e. up to ~60–120 s later. The spec's
  propagation bound applies to notification creation; recorded in case the
  owning UI change needs low-latency state-change events.
- **O-3 (baseline contract tool drift):** `@asyncapi/cli validate` also exits
  11 on the pre-existing `contracts/asyncapi/event-hub.yaml` and
  `contracts/asyncapi/product-catalog.yaml` with the same rule
  (component-scoped operation message refs); outside this change.
- **O-4 (seed semantics):** `ensure_rule` is `ON CONFLICT (name) DO NOTHING`
  (create-only by design); a code-only re-deploy of an existing stack would not
  update already-seeded rules. The live dev rules were verified correct; PATCH
  is the update path.
- **O-5 (project-management PATCH owner, pre-existing):** `ProjectTaskPatch.owner`
  is `str | None` with no `minLength` check, so `{"owner": ""}` is accepted and
  stored as an empty-string owner, contrary to the contract's `minLength: 1`.
  Pre-existing; minor if worth a follow-up.

## Board

- **Verified + closed (raiser):** `m-2810` (RC-1) — reply `m-2830`, verified,
  closed; `m-2809` (RC-3 design decision `m-2820`) — reply `m-2831`, verified,
  closed.
- **Answered:** `m-2824` (test-stage re-test review request) — reply `m-2833`
  with the PASS verdict and verification evidence.
- **Advisory (non-actionable) posted this round:** `m-2832` RC-3 follow-up
  (backend-developer code + pins, technical-designer design.md) — cc
  technical-designer.
- **Earlier advisories still open for their owners:** `m-2811` RC-5
  (devops-engineer), `m-2812` RC-2 (backend-developer), `m-2813` RC-6
  (backend-developer), `m-2815` RC-7 (tech-writer). `m-2814` RC-4 and `m-2816`
  RC-8 were answered (`m-2823`, `m-2825`) and accepted as deferred advisories.
- Earlier code-reviewer-addressed handoffs (`m-2661`, `m-2677`, `m-2695`,
  `m-2706`, `m-2713`, `m-2764`, `m-2784`, `m-2801`) carry code-reviewer
  answers from prior rounds and await their raisers to verify/close.

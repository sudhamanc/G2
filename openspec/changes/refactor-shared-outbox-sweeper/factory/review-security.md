# Security review — refactor-shared-outbox-sweeper

Mode: `code` (post-test re-review) · Reviewer: security-reviewer · Date: 2026-12-28
Change: `refactor-shared-outbox-sweeper` · Stage: `review-security`
Run: `e4942487-8773-4fa9-83ad-1a17ef93cd27` (attempt 1; rework cycle 1)
Implementation digest: `2ca9a81f66693eedfbccace34d6aacf93d0a452c16a3205c6aa5fe0f5fdf8d5d`
Test run: `6bd5aaa6-d8d5-4c93-9cef-a10359aa0d6a:1`
Validation run: `d96a55ef-f9a1-4dca-ac01-7d2b8c55c3e6:1`
Checkout: `/Users/sudhamanc/Desktop/Github/Galaxy2.0-worktrees/refactor-shared-outbox-sweeper`
Branch: `change/refactor-shared-outbox-sweeper` (base `a56c4409`; build + test + docs work uncommitted)

Prior review: run `4d62e9d4-c50e-4499-a46a-e3d113eb1a9e`, digest
`4fba2e8cb1a8ce98801b84645bf26f1d15b225673e468f9eba474bf0daa26c25`, test run
`67e101fa-0c44-41fe-98ae-ece55c71bcaa:1` — PASS. This review re-validates the
whole change at the new digest and test receipt because a new test attempt
(`6bd5aaa6-d8d5-4c93-9cef-a10359aa0d6a:1`) supersedes the earlier approval.

---

## Verdict

**PASS** — no blocker, major or new minor security findings.
Both threat-model findings (SEC-TM-1, SEC-TM-2) remain verified implemented.
The delta since the prior PASS is **docs and test-report text only** (AD-1
docs fix, log entry 51; R-1 TDD-evidence report correction, log entries 52–53):
no production or test code changed (verified by mtime scan of `services/`,
`packages/`, `tests/`, `simulators/` — no `.py` file modified after the prior
review; `git diff` unchanged in scope). No security claim in the updated docs
or test report was weakened. One pre-existing dependency CVE advisory remains
non-blocking (`uv.lock` unchanged).

---

## Delta since the prior PASS

| Change | Log entry / board | Files | Security impact |
|---|---|---|---|
| AD-1 docs fix | entry 51; `m-3683` / `m-3704` | `packages/py-common/README.md`, `docs/demo/refactor-shared-outbox-sweeper.md` | Docs only. README/demo now describe the delivered guard (`tests/repo/test_no_fstring_sql.py`, 8 tests) and cross-component integration suite (`tests/integration/test_shared_outbox_tail_contract.py`, 7 tests); stale "pending / not yet present" wording removed. Security statements verified accurate: allow-list exactly two commented entries (`db.py`, `event_hub/sweeper.py`), SEC-TM-2 accepted residuals (lowercase SQL in f-strings, bare dynamic `.join` with non-SQL literal fragments, indirect getattr-style construction), helper fail-closed validation as runtime backstop, guard = regression prevention not a sandbox. Nothing weakens or contradicts the threat model. |
| R-1 TDD evidence correction | entries 52–53; `m-3684` / `m-3714` | `factory/test-report.md` | Report only (`backend-developer` changed []); retro red→green evidence for Phase A 1.1–1.4 against baseline `2b922140`. No production or test code changed. |
| Re-test | entry 53; test key `6bd5aaa6-d8d5-4c93-9cef-a10359aa0d6a:1` | `factory/test-report.md` | Fresh receipt at digest `2ca9a81f…`; validation receipt unchanged `d96a55ef-…:1`. |

Verified no code/test delta: `find services packages tests simulators -name '*.py' -newermt '2026-12-28 01:23:53'` returned no files; latest source/test mtimes are from the build/test stage on 2026-12-27.

---

## Inputs reviewed

- `factory/threat-model.md` (assets, trust boundaries, STRIDE, §5 focus
  analysis, findings SEC-TM-1 / SEC-TM-2, §7 mitigation table)
- `design.md` (HLD + LLD §A–§J), `proposal.md`, `specs/py-common/spec.md`
- `factory/test-report.md` (updated traceability, suites, coverage, operational
  evidence, pre-existing notes)
- `factory/log.md` entries 47–53 (T-ADV-1, AD-1 docs fix, R-1 evidence, re-test)
- Board thread `m-3614` (test-engineer review-request), `m-1585` / `m-3545`
  (SEC-TM-2 accepted residual + reply)
- Updated `packages/py-common/README.md` and
  `docs/demo/refactor-shared-outbox-sweeper.md` security sections
- AGENTS.md §8.4 (SQL safety), §8.6 (security), §2.4 (events/outbox), §8.3

## Scope of the diff reviewed

`git diff --stat` + untracked files (excluding `.opencode/board/**`):
74 files in the change — `packages/py-common` (db.py, outbox.py, events.py,
audit.py, `__init__.py`, README), 12 service repositories / domain modules /
`events.py` shims, their tests, `tests/repo/test_no_fstring_sql.py`,
`tests/integration/test_shared_outbox_tail_contract.py`, design/spec/test
records, `docs/demo/refactor-shared-outbox-sweeper.md`.

Out of scope and verified untouched: `contracts/**`, `infra/**`, `agents/**`,
`apps/**`, `m2m.py`, `deps.py`, `pyproject.toml`, `uv.lock`, `package.json`,
`package-lock.json`. No new endpoint, auth path, IAM role, env var, secret
reference, egress target, model profile, agent/MCP tool or UI surface exists.

---

## Findings

| ID | Severity | Owner | Status | Summary |
|---|---|---|---|---|
| SEC-TM-1 | minor | technical-designer / backend-developer | **Resolved — verified** | `SQL_IDENTIFIER_RE` uses `re.Pattern.fullmatch` and the pattern carries no `$` anchor (`db.py:327,350`); `safe_identifier("product_ordering_outbox\n")` rejects fail-closed. Pinned by `test_safe_identifier_rejects_trailing_newline_sec_tm_1` (asserts `"$" not in SQL_IDENTIFIER_RE.pattern`, `fullmatch(..., "\n") is None`) — PASS. README/demo now state the same (no `$` anchor, `fullmatch`). |
| SEC-TM-2 | minor | technical-designer | **Resolved — verified** | Guard docstring records the accepted residual (lowercase SQL in f-strings, bare dynamic `.join` with non-SQL literal fragments, indirect getattr-style construction; helper fail-closed validation as runtime backstop, code review owns residual) and dynamic-operand `.join` calls are flagged when SQL-shaped (`tests/repo/test_no_fstring_sql.py:49-59,181-188,262-267`). Reply posted in `m-1585` (`m-3545`); `m-1585` closed. README/demo describe the same boundary accurately. Self-tests + tree test green (8 passed). |
| ADVISORY-1 | advisory (pre-existing, not introduced) | devops-engineer | Recorded | `uv run --with pip-audit pip-audit` reports 1 known vulnerability: `pillow 13.0.0` `CVE-2026-137940` (transitive via `fpdf2` in project-management). No dependency or lockfile file changed in this change; identical to `test-report.md` PRE-6. `npm audit --omit=dev` → 0 vulnerabilities. Advisory board message `m-3674` posted. |

No blocker, major or new minor finding. No production code changed by the
test stage or since the prior review, and the test-stage files add no security
surface.

---

## Threat-model mitigations verified

| Threat-model claim | Verified? | Evidence |
|---|---|---|
| Identifier validation fail-closed at composition, before SQL text exists; rejected value never echoed | **Yes** | `db.py:342-352` (`safe_identifier`, `fullmatch`, message names the rule only), `db.py:381-397` (`order_by_clause`, `_ORDER_BY_TERM_RE.fullmatch`), `db.py:471-482` (`delete_from`), `db.py:485-505` (`insert_select_if_absent`); `test_safe_identifier_message_never_echoes_value`, `test_extension_composer_messages_never_echo_rejected_identifier` PASS |
| Identifiers match the platform family (`^[a-z_][a-z0-9_]*$`); hostile characters (`;`, `--`, `/*`, quotes, dots, spaces, uppercase, leading digits, empty, trailing newline) rejected | **Yes** | `SQL_IDENTIFIER_RE` (`db.py:327`); `test_safe_identifier_rejects` + trailing-newline test PASS; `test_order_by_clause_rejects` / `accepts` / `emits_term_as_passed` PASS |
| Clause fragments (`where`, `set_fragments`, `fold_sql`) reject `;`, `--`, `/*` and are never echoed; fragments are fixed literals | **Yes** | `db.py:339,355-367`; `test_fragments_reject_terminator_and_comments`, `test_insert_select_if_absent_rejects_hostile_fold_fragment`, `test_delete_from_rejects_terminator_and_comments` PASS; guard tree test enforces structure |
| Values stay `%s`-bound; generated SQL byte-identical (goldens) | **Yes** | Grep of diff shows only `%s`-bound params; hostiles in `test_common_outbox.py` (`hostile`, `EVIL`) bound as params (`hostile not in sql`, `params == (evil,)`) PASS; targeted goldens for product-ordering, project-management, integration-hub, model-registry, party-account, identity-access PASS; full py-common 475 PASS |
| All flagged SQL construction sites migrated; allow-list is exactly `db.py` + `event_hub/sweeper.py` | **Yes** | `tests/repo/test_no_fstring_sql.py` 8 passed (tree test zero violations); allow-list test pins exactly the two entries with rationales; allow-listed sweeper `{table}` is regex-validated (`sweeper.py:69,173`); `git diff --name-only` confirms only `db.py` and `sweeper.py` carry permitted construction |
| Outbox tail: publish failures absorbed, never raise; per-row isolation; no added duplicate suppression (at-least-once + consumer dedupe on `eventId`); conditional mark per row unchanged | **Yes** | `outbox.py:117-180` (both `publisher.publish` and `transaction(work)` wrapped, every branch `continue`/absorb, no dedupe layer); mark SQL byte-identical via `update_from` (`outbox.py:59-81`); error-matrix + relocation suites PASS; integration suite 7 PASS (503 absorbed, sweep republish same id/envelope, dedupe skip, race single marker) |
| Secrets never in logs, events or step results; `assert_no_secrets` runs before any row write; tail logs carry `eventId`/`status`/`error_type` only | **Yes** | `events.py:315` `assert_no_secrets(envelope, …)` precedes `conn.execute(insert_into…)` at `:327`; `OutboxBinding.write` is a pure pass-through (`outbox.py:109-115`); tail warnings carry only `eventId` + `status`/`error_type` (`outbox.py:145-179`); shared logger attaches `CorrelationFilter` + `RedactionFilter` (`observability.py:188-189`); `test_write_passes_through_to_owned_writer`, `test_tail_logs_carry_no_payload` PASS; diff adds no logging of envelopes/payloads |
| No new auth, egress, secrets or IAM surface; integration-hub appointment-notification retryable-503 ingress unchanged | **Yes** | Diff touches only `services/integration-hub/src/integration_hub/repository.py` (SQL composition); no ingress/notification code changed; `services/integration-hub/tests/test_notifications.py` 17 PASS; no `m2m.py`/`deps.py`/`infra/**`/`contracts/**` change; tail calls only env-configured `GALAXY_HUB_PUBLISH_URL` |
| Mass-assignment allow-lists preserved in patch-UPDATE migration | **Yes** | Diff shows `_*_PATCHABLE_*_COLUMNS` dicts unchanged; only statement composition moved to `update_from`; state-change golden tests PASS |
| Guard is regression prevention (not a sandbox); helper is runtime backstop; accepted residual documented | **Yes** | Docstring + self-tests (`test_guard__accepted_residual_classes_are_not_flagged_within_contract`, `test_guard__docstring_records_the_accepted_residual_and_allowlist_policy`) PASS; tree test PASS; README/demo now accurately describe the delivered guard and residual |
| New tests perform no live cloud/network calls | **Yes** | `tests/integration/test_shared_outbox_tail_contract.py` uses in-memory fakes (`_FakeOutboxDB`, `_FakeEventBus`, `_FakeDdb`, `_RecordingPublisher`) and a frozen sweeper clock; no `boto3`/`requests`/`httpx`/`urllib`/`subprocess`/`socket` imports; no `@pytest.mark.cloud`; `tests/repo` is pure AST/file reads |
| Dependency audits where lockfiles exist | **Yes** | `npm audit --omit=dev` → 0 vulnerabilities; `uv run --with pip-audit pip-audit` → 1 known vulnerability, `pillow 13.0.0 CVE-2026-137940` (pre-existing, no dependency delta — see ADVISORY-1) |

---

## Code review checks

### Access / authentication
- No route, authorizer, Verified Permissions policy, MFA/Cognito, IAM role or
  policy file changed (`git diff --name-only` grep for `infra/`, `contracts/`,
  `agents/`, `apps/`, `m2m`, `deps` → none).
- Simulators and callback receivers untouched.
- `OutboxBinding.__post_init__` validates the table at construction, so a bad
  registry value fails at import (`outbox.py:101-107`) — fail-closed preserved.

### Input handling / SQL safety (AGENTS.md §8.4 — the point of the change)
- Parameterized SQL only: values remain `%s`-bound; diff grep finds no new
  literal interpolation of request-derived values.
- No `eval`/`exec` added in changed Python files (grep: none).
- Helpers validate identifiers fail-closed (`ValueError`, no value echo) and
  reject fragment terminators/comments; `insert_into`/`insert_select_if_absent`
  generate placeholders from the column count (no caller text reaches the
  placeholder shape).
- Guard allow-list is exactly two commented entries and the tree test proves
  zero violations outside them; the test also asserts the allow-list equals the
  two sanctioned paths so widening is a visible, failing diff.
- `order_by_clause` accepts only `identifier [ASC|DESC]` term shapes, closing
  the project-management `_paged_query` sort-field path (`test_paged_query_rejects_hostile_order_by_term` PASS).
- `insert_select_if_absent`'s `fold_sql` is fragment-validated; the
  product-ordering audit fold is now a fixed literal (verified in diff), the
  py-common `AuditWriter` callers pass fixed fold fragments.
- `notifications.delete_older_than` composes the retention DELETE through
  `delete_from` + `select_from` with `safe_identifier` and the fixed
  `RETENTION_TABLES` whitelist checked first.

### Secrets
- Secret-pattern scan of changed Python files (`(api[_-]?key|secret|password|token)\s*[:=]`, values redacted):
  hits only in test fixtures — Secrets Manager ARN references, test sentinels,
  and a `next_token` parameter annotation (type hint, not a credential). No
  production file match; the two new test files contain no secret values.
- No new Secrets Manager reference, secret ARN or env var; `deps.py`/`m2m.py`
  untouched; `assert_no_secrets` ordering preserved.
- `Outbox` warning logs carry only `eventId`, `status` or `error_type`;
  `CorrelationFilter` stamps `correlation_id`; `RedactionFilter` applies.

### Dependencies
- No lockfile/manifest change. `npm audit --omit=dev`: 0 vulnerabilities.
- `pip-audit`: 1 known vulnerability (`pillow 13.0.0 CVE-2026-137940`),
  pre-existing and unrelated to this change — recorded as advisory.

### Frontend / AI
- No frontend files changed (no token storage, no HTML injection surface).
- No agent, MCP tool, Gateway config or eval set changed; no tool allowlist or
  confirmation flow affected.

### Outbox publish-tail security properties
- The shared tail never raises for publish or marking failures; every branch
  logs and continues; per-row marking transaction preserved (no OCC/race shape
  change).
- No added idempotency/dedupe layer: at-least-once with consumer dedupe on
  `eventId` preserved; conditional mark text byte-identical.
- Warning logs contain no payload; `_metrics.add_metric("PublishFailures", "Count", 1)`
  only on publish failures.
- Factory exception remains outside the try (documented threat-model note b;
  matches design §A.2 and the canonical tails).

---

## Verification performed (this review, run e4942487)

| Check | Command / inspection | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest refactor-shared-outbox-sweeper` | `2ca9a81f66693eedfbccace34d6aacf93d0a452c16a3205c6aa5fe0f5fdf8d5d` — matches assigned |
| Evidence digest after review | same command after writing this report | `2ca9a81f66693eedfbccace34d6aacf93d0a452c16a3205c6aa5fe0f5fdf8d5d` — matches assigned (unchanged) |
| Delta verification | `find services packages tests simulators -name '*.py' -newermt '2026-12-28 01:23:53'` | no code/test file modified since the prior review; `git diff` scope unchanged |
| SQL-safety guard | `uv run pytest tests/repo -q` | 8 passed |
| Cross-component outbox contract | `uv run pytest tests/integration/test_shared_outbox_tail_contract.py -q` | 7 passed |
| py-common full suite | `uv run pytest packages/py-common/tests -q` | 475 passed (outbox 100%, db helpers 91%, package 94% coverage from prior run; no code change since) |
| Orchestration convergence pins | `uv run pytest services/orchestration/tests/test_events.py -q` | 29 passed |
| Integration-hub appointment-notification ingress | `uv run pytest services/integration-hub/tests/test_notifications.py -q` | 17 passed |
| Targeted SQL byte-identity + hostile-input tests (5 groups) | project-management, model-registry, party-account, identity-access, product-ordering targeted `-k` runs | all passed (4+6+5+2+6 = 23 passed) |
| Secret pattern scan (redacted) | grep `(api[_-]?key\|secret\|password\|token)[[:space:]]*[:=]` over changed files and new test files | only test ARN references, test sentinels and a `next_token` type hint; no production hit |
| `eval`/`exec` scan of changed Python | `git diff --name-only -- '*.py' \| xargs grep -lE '(eval\|exec)\('` | none |
| Scope check | `git diff --name-only` for `infra/`, `contracts/`, `agents/`, `apps/`, `m2m`/`deps`, manifests/lockfiles | none changed |
| npm production audit | `npm audit --omit=dev` | 0 vulnerabilities |
| Python dependency audit | `uv run --with pip-audit pip-audit` | 1 known vulnerability: `pillow 13.0.0 CVE-2026-137940` (pre-existing; no dependency delta) |
| New-test cloud-call check | imports scan of the two new test files | no cloud/network/subprocess imports; in-memory fakes only |
| Docs security-claim check | README lines 144-145, 238-267; demo lines 123-137 | guard (8 tests), integration suite (7 tests), two-entry allow-list, SEC-TM-1 `fullmatch`, SEC-TM-2 residual and helper backstop all accurately described; no weakened claim |
| log.md receipt check | entries 47–53 | T-ADV-1, AD-1 docs, R-1 evidence, re-test all recorded; digest `2ca9a81f…` / test run `6bd5aaa6…:1` / validation `d96a55ef…:1` |
| Board | `m-3614` acknowledged/replied; `m-1585` reply `m-3545` verified; inbox `--to security-reviewer --run e4942487…` empty | verified |

---

## Residual risk and notes

- **Concentration risk (threat-model D-3)** is accepted and mitigated as
  designed: the pre-migration py-common error-matrix suite, the integration
  contract suite and unchanged per-service suites are green.
- **Guard residual (SEC-TM-2)** remains by design: lowercase SQL in f-strings
  and indirect construction are outside the regression-prevention contract;
  the helper's fail-closed runtime validation is the backstop and code review
  owns it. Dynamic-operand `.join` is now flagged when SQL-shaped. The updated
  README/demo describe this boundary accurately.
- **Pre-existing repository-wide findings** recorded by the test engineer
  (root pytest duplicate-basename collection, identity-access isort config,
  root ruff, combined `tests/security`, untouched workspace collection gaps)
  are untouched by this change and remain out of scope.
- **Pre-existing dependency advisory (ADVISORY-1)**: `pillow 13.0.0
  CVE-2026-137940` (transitive via `fpdf2` in project-management). No dependency
  file changed in this change; owner `devops-engineer`; advisory posted.
- The test-engineer's `m-3614` body carries the superseded digest
  `8c9a39e9…` (pre-T-ADV-1); the refreshed receipt is verified at
  `2ca9a81f…` / `6bd5aaa6-d8d5-4c93-9cef-a10359aa0d6a:1` and is the value used
  for this review.

## Verdict rationale

All required threat-model mitigations are implemented and verified in the
delivered code and by fresh passing checks in the assigned checkout at the new
digest and test receipt. SEC-TM-1 and SEC-TM-2 are resolved and closed. The
delta since the prior PASS is docs/report text only with no code or test
change and no weakened security claim. SQL composition is fail-closed, values
remain bound, generated SQL is byte-identical by goldens, and the guard holds
with a two-entry allow-list. The shared outbox tail adds no secrets/PII to
logs, preserves `assert_no_secrets` ordering, adds no auth/egress/secrets
surface and keeps at-least-once + consumer-dedupe semantics. No blocker, major
or new minor finding → **PASS**.

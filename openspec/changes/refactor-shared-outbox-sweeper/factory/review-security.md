# Security review — refactor-shared-outbox-sweeper

Mode: `code` (post-test re-review at merged base) · Reviewer: security-reviewer · Date: 2026-12-28
Change: `refactor-shared-outbox-sweeper` · Stage: `review-security`
Run: `b85269a3-ef7a-47b1-ba5b-f9a1b9425dd0` (attempt 1)
Implementation digest: `ac64e04a31f7667bcff7ccac85b307dff41c0d4ee2b7a0190c59b2cc83adbcee`
Test run: `ff285b46-fe15-4ca3-b505-ecd52c5f0920:1`
Validation run: `d96a55ef-f9a1-4dca-ac01-7d2b8c55c3e6:1`
Checkout: `/Users/sudhamanc/Desktop/Github/Galaxy2.0-worktrees/refactor-shared-outbox-sweeper`
Branch: `change/refactor-shared-outbox-sweeper`, HEAD `da8bb4d4`
(feature commit `1e834ea7` + main merges `3d768a93`, `04985684`; factory records
modified in the worktree)

Prior reviews: run `4d62e9d4` at digest `4fba2e8c…` / testRun `67e101fa…:1`
PASS; run `e4942487` at digest `2ca9a81f…` / testRun `6bd5aaa6…:1` PASS.
This review re-validates the whole change at the merged-base digest and the
fresh test receipt (`ff285b46-fe15-4ca3-b505-ecd52c5f0920:1`) because the base
merge moves the implementation digest and a new test attempt supersedes the
earlier approval.

---

## Verdict

**PASS** — no blocker, major or new minor security findings.
Both threat-model findings (SEC-TM-1, SEC-TM-2) remain verified implemented.
The base merge (`3d768a93` perf, `04985684` roadmap Writes) introduced **no
security-relevant change to this change's delivered code or tests**: the only
overlap between the feature commit `1e834ea7` and main's commits is an
import-sort-only edit to `services/identity-access/tests/test_audit_entries.py`;
all other overlaps are conftest fixture scoping (session-scoped moto, same
fakes/assertions). All relied-on checks re-run green at the merged base. One
pre-existing dependency CVE advisory (`uv.lock` unchanged) remains
non-blocking.

---

## Base merge impact assessment

Feature commit `1e834ea7` (234 files) is unchanged at HEAD except for the
overlap below. Verified with:

- `git show --name-only --format= 1e834ea7` ∩ `git diff --name-only 1e834ea7 HEAD`
  → exactly one file: `services/identity-access/tests/test_audit_entries.py`.
  Its diff is import re-ordering only (`from identity_access import audit_entries`
  moved above the test-support imports) — no assertion, fixture or SQL golden
  changed.
- Feature commit touches none of `infra/`, `contracts/`, `agents/`, `apps/`,
  `scripts/`, `m2m.py`, `deps.py`, `pyproject.toml`, `uv.lock`,
  `package.json`, `package-lock.json`.
- `git diff 1e834ea7 HEAD -- packages/py-common/README.md docs/demo/refactor-shared-outbox-sweeper.md`
  → empty (docs exactly as reviewed previously).
- Working tree status: only `.opencode/agents/*` and the factory records
  (`log.md`, `test-report.md`) are modified; no code or test file is dirty.

Main's `3d768a93` (64 files) reviewed via `--stat` and targeted diffs:

- **Conftests (touched services)** — the changed conftests (`billing-bridge`,
  `event-hub`, `identity-access`, `integration-hub`, `inventory-sync`,
  `orchestration`, `party-account`, `product-catalog`, `product-ordering`,
  `project-management`, `service-catalog`, `service-ordering`) only hoist
  `moto.mock_aws` to a session-scoped fixture and re-create tables per test;
  the same fakes (`FakeDSQL`/`FakeSecrets`/`FakeVP`/`PosterRecorder`) and
  fixture wiring remain. No security assertion was removed or loosened.
- **`infra/lib/constructs/galaxy-python-function.ts`** — bundling/caching
  optimization (dependency export cache, source-tree copy exclusions) only;
  no IAM/policy, environment, secret or network change (grep for
  `addToPolicy|grant|Role|iam|addEnvironment|environment` in the diff shows
  only a `process.env` cache-dir read).
- **Main-owned service perf paths** (`product-ordering` `accept.py` /
  `m2m.py`, `notifications` `m2m.py`, `integration-hub` `health.py`,
  `simulators/cpq` `store.py`) — these files are outside this change's write
  scope. Spot-checked: thread pools only parallelize independent reads /
  health checks; M2M token exchange is serialized by a lock and still reads
  the secret from Secrets Manager at runtime, never logs the request, and
  reports only the exception type; the DynamoDB counter uses an atomic
  expression under a lock. No credential exposure or SSRF change observed.
- **`tests/run_all_pytest.py`** — parallelizes per-package pytest runs; no
  test or check removed. `tests/security/test_orchestration_security.py`
  only shortens durable-test poll intervals.

---

## Inputs reviewed

- `factory/threat-model.md` (assets, trust boundaries, STRIDE, §5 focus
  analysis, findings SEC-TM-1 / SEC-TM-2, §7 mitigation table)
- `design.md` (HLD + LLD §A–§J), `proposal.md`, `specs/py-common/spec.md`
- `factory/test-report.md` (updated at merged base digest `ac64e04a…`)
- `factory/log.md` entries 47–57 (T-ADV-1, AD-1, R-1, re-test, merged-base
  re-run entry 57)
- Board thread `m-3614` (test-engineer review-request; acked, replies
  `m-3675`, `m-3727`), `m-1585` / `m-3545` (SEC-TM-2 accepted residual)
- `packages/py-common/README.md` and
  `docs/demo/refactor-shared-outbox-sweeper.md` security sections
- AGENTS.md §8.4 (SQL safety), §8.6 (security), §2.4 (events/outbox), §8.3

## Scope of the change reviewed

Feature commit `1e834ea7`: 234 files — `packages/py-common` (db.py, outbox.py,
events.py, audit.py, `__init__.py`, README), 12 service repositories / domain
modules / `events.py` shims, their tests, `tests/repo/test_no_fstring_sql.py`,
`tests/integration/test_shared_outbox_tail_contract.py`, design/spec/test
records, `docs/demo/refactor-shared-outbox-sweeper.md`.

Out of scope and verified untouched **by this change**: `contracts/**`,
`infra/**`, `agents/**`, `apps/**`, `scripts/**`, `m2m.py`, `deps.py`,
manifests and lockfiles. No new endpoint, auth path, IAM role, env var, secret
reference, egress target, model profile, agent/MCP tool or UI surface exists.

---

## Findings

| ID | Severity | Owner | Status | Summary |
|---|---|---|---|---|
| SEC-TM-1 | minor | technical-designer / backend-developer | **Resolved — verified** | `SQL_IDENTIFIER_RE` uses `re.Pattern.fullmatch` and the pattern carries no `$` anchor (`db.py:327,350` at HEAD); `safe_identifier("product_ordering_outbox\n")` rejects fail-closed. Pinned by `test_safe_identifier_rejects_trailing_newline_sec_tm_1` (asserts `"$" not in SQL_IDENTIFIER_RE.pattern`, `fullmatch(..., "\n") is None`) — PASS. |
| SEC-TM-2 | minor | technical-designer | **Resolved — verified** | Guard docstring records the accepted residual (lowercase SQL in f-strings, bare dynamic `.join` with non-SQL literal fragments, indirect getattr-style construction; helper fail-closed validation as runtime backstop, code review owns residual) and dynamic-operand `.join` calls are flagged when SQL-shaped (`tests/repo/test_no_fstring_sql.py:49-59,181-188,262-267`). Reply posted in `m-1585` (`m-3545`); `m-1585` closed. Allow-list unchanged: exactly `packages/py-common/src/galaxy_common/db.py` and `services/event-hub/src/event_hub/sweeper.py`. |
| ADVISORY-1 | advisory (pre-existing, not introduced) | devops-engineer | Recorded | `uv run --with pip-audit pip-audit` reports 1 known vulnerability: `pillow 13.0.0` `CVE-2026-137940` (transitive via `fpdf2` in project-management). No dependency or lockfile file changed by this change; identical to `test-report.md` PRE-6. `npm audit --omit=dev` → 0 vulnerabilities. Advisory board message `m-3674` posted. |

No blocker, major or new minor finding. No production code changed since the
prior PASS, and the test-stage files add no security surface.

---

## Threat-model mitigations verified (at merged HEAD `da8bb4d4`)

| Threat-model claim | Verified? | Evidence |
|---|---|---|
| Identifier validation fail-closed at composition, before SQL text exists; rejected value never echoed | **Yes** | `db.py:342-352` (`safe_identifier`, `fullmatch`, message names the rule only), `db.py:381-397` (`order_by_clause`, `_ORDER_BY_TERM_RE.fullmatch`), `db.py:471-482` (`delete_from`), `db.py:485-505` (`insert_select_if_absent`); `test_safe_identifier_message_never_echoes_value`, `test_extension_composer_messages_never_echo_rejected_identifier` PASS |
| Identifiers match the platform family (`^[a-z_][a-z0-9_]*$`); hostile characters (`;`, `--`, `/*`, quotes, dots, spaces, uppercase, leading digits, empty, trailing newline) rejected | **Yes** | `SQL_IDENTIFIER_RE` (`db.py:327`); `test_safe_identifier_rejects` + trailing-newline test PASS; `test_order_by_clause_rejects` / `accepts` / `emits_term_as_passed` PASS |
| Clause fragments (`where`, `set_fragments`, `fold_sql`) reject `;`, `--`, `/*` and are never echoed; fragments are fixed literals | **Yes** | `db.py:339,355-367`; `test_fragments_reject_terminator_and_comments`, `test_insert_select_if_absent_rejects_hostile_fold_fragment`, `test_delete_from_rejects_terminator_and_comments` PASS; guard tree test enforces structure |
| Values stay `%s`-bound; generated SQL byte-identical (goldens) | **Yes** | Grep of the feature commit shows only `%s`-bound params; hostiles in `test_common_outbox.py` (`hostile`, `EVIL`) bound as params (`hostile not in sql`, `params == (evil,)`) PASS; targeted goldens for product-ordering, project-management, integration-hub, model-registry, party-account, identity-access PASS; full py-common 475 PASS |
| All flagged SQL construction sites migrated; allow-list is exactly `db.py` + `event_hub/sweeper.py` | **Yes** | `tests/repo/test_no_fstring_sql.py` 8 passed (tree test zero violations); allow-list test pins exactly the two entries with rationales; allow-listed sweeper `{table}` is regex-validated (`sweeper.py:69,173`); feature commit's production diff confirms only `db.py` and `sweeper.py` carry permitted construction |
| Outbox tail: publish failures absorbed, never raise; per-row isolation; no added duplicate suppression (at-least-once + consumer dedupe on `eventId`); conditional mark per row unchanged | **Yes** | `outbox.py:117-180` (both `publisher.publish` and `transaction(work)` wrapped, every branch `continue`/absorb, no dedupe layer); mark SQL byte-identical via `update_from` (`outbox.py:59-81`); error-matrix + relocation suites PASS; integration suite 7 PASS (503 absorbed, sweep republish same id/envelope, dedupe skip, race single marker) |
| Secrets never in logs, events or step results; `assert_no_secrets` runs before any row write; tail logs carry `eventId`/`status`/`error_type` only | **Yes** | `events.py:315` `assert_no_secrets(envelope, …)` precedes `conn.execute(insert_into…)` at `:327` (unchanged at HEAD); `OutboxBinding.write` is a pure pass-through (`outbox.py:109-115`); tail warnings carry only `eventId` + `status`/`error_type` (`outbox.py:145-179`); shared logger attaches `CorrelationFilter` + `RedactionFilter` (`observability.py:188-189`); `test_write_passes_through_to_owned_writer`, `test_tail_logs_carry_no_payload` PASS; no new logging of envelopes/payloads in the diff |
| No new auth, egress, secrets or IAM surface; integration-hub appointment-notification retryable-503 ingress unchanged | **Yes** | Feature diff touches only `services/integration-hub/src/integration_hub/repository.py` (SQL composition); no ingress/notification code changed; `services/integration-hub/tests/test_notifications.py` 17 PASS; no `m2m.py`/`deps.py`/`infra/**`/`contracts/**` change by this change; tail calls only env-configured `GALAXY_HUB_PUBLISH_URL` |
| Mass-assignment allow-lists preserved in patch-UPDATE migration | **Yes** | Feature diff shows `_*_PATCHABLE_*_COLUMNS` dicts unchanged; only statement composition moved to `update_from`; state-change golden tests PASS |
| Guard is regression prevention (not a sandbox); helper is runtime backstop; accepted residual documented | **Yes** | Docstring + self-tests (`test_guard__accepted_residual_classes_are_not_flagged_within_contract`, `test_guard__docstring_records_the_accepted_residual_and_allowlist_policy`) PASS; tree test PASS; README/demo accurately describe the delivered guard and residual |
| New tests perform no live cloud/network calls | **Yes** | `tests/integration/test_shared_outbox_tail_contract.py` uses in-memory fakes (`_FakeOutboxDB`, `_FakeEventBus`, `_FakeDdb`, `_RecordingPublisher`) and a frozen sweeper clock; no `boto3`/`requests`/`httpx`/`urllib`/`subprocess`/`socket` imports; no `@pytest.mark.cloud`; `tests/repo` is pure AST/file reads |
| Dependency audits where lockfiles exist | **Yes** | `npm audit --omit=dev` → 0 vulnerabilities; `uv run --with pip-audit pip-audit` → 1 known vulnerability, `pillow 13.0.0 CVE-2026-137940` (pre-existing, no dependency delta — see ADVISORY-1) |

---

## Code review checks

### Access / authentication
- No route, authorizer, Verified Permissions policy, MFA/Cognito, IAM role or
  policy file changed by this change (`git show --name-only 1e834ea7` scope
  check → none of `infra/`, `contracts/`, `agents/`, `apps/`, `scripts/`).
- Simulators and callback receivers untouched by this change.
- `OutboxBinding.__post_init__` validates the table at construction, so a bad
  registry value fails at import (`outbox.py:101-107`) — fail-closed preserved.

### Input handling / SQL safety (AGENTS.md §8.4 — the point of the change)
- Parameterized SQL only: values remain `%s`-bound; feature diff finds no new
  literal interpolation of request-derived values.
- No `eval`/`exec` added in the change's Python files (grep: none).
- Helpers validate identifiers fail-closed (`ValueError`, no value echo) and
  reject fragment terminators/comments; `insert_into`/`insert_select_if_absent`
  generate placeholders from the column count (no caller text reaches the
  placeholder shape).
- Guard allow-list is exactly two commented entries and the tree test proves
  zero violations outside them; the test asserts the allow-list equals the two
  sanctioned paths so widening is a visible, failing diff.
- `order_by_clause` accepts only `identifier [ASC|DESC]` term shapes, closing
  the project-management `_paged_query` sort-field path (`test_paged_query_rejects_hostile_order_by_term` PASS).
- `insert_select_if_absent`'s `fold_sql` is fragment-validated; the
  product-ordering audit fold is a fixed literal; py-common `AuditWriter`
  callers pass fixed fold fragments.
- `notifications.delete_older_than` composes the retention DELETE through
  `delete_from` + `select_from` with `safe_identifier` and the fixed
  `RETENTION_TABLES` whitelist checked first.

### Secrets
- Secret-pattern scan of the feature's Python files
  (`(api[_-]?key|secret|password|token)\s*[:=]`, values redacted): hits only in
  test fixtures — Secrets Manager ARN references, test sentinels, and a
  `next_token` parameter type hint. No production file match.
- No new Secrets Manager reference, secret ARN or env var; `deps.py`/`m2m.py`
  untouched by this change; `assert_no_secrets` ordering preserved.
- `Outbox` warning logs carry only `eventId`, `status` or `error_type`;
  `CorrelationFilter` stamps `correlation_id`; `RedactionFilter` applies.

### Dependencies
- No lockfile/manifest change by this change. `npm audit --omit=dev`: 0
  vulnerabilities. `pip-audit`: 1 pre-existing known vulnerability (`pillow
  13.0.0 CVE-2026-137940`), recorded as advisory.

### Frontend / AI
- No frontend files changed by this change (no token storage, no HTML
  injection surface). No agent, MCP tool, Gateway config or eval set changed.

### Outbox publish-tail security properties
- The shared tail never raises for publish or marking failures; every branch
  logs and continues; per-row marking transaction preserved.
- No added idempotency/dedupe layer: at-least-once with consumer dedupe on
  `eventId` preserved; conditional mark text byte-identical.
- Warning logs contain no payload; `_metrics.add_metric("PublishFailures", "Count", 1)`
  only on publish failures.
- Factory exception remains outside the try (documented threat-model note b;
  matches design §A.2 and the canonical tails; cross-referenced by code-review
  wording nit AD-2 `m-3682`, non-security).

---

## Verification performed (this review, run b85269a3)

| Check | Command / inspection | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest refactor-shared-outbox-sweeper` | `ac64e04a31f7667bcff7ccac85b307dff41c0d4ee2b7a0190c59b2cc83adbcee` — matches assigned |
| Evidence digest after review | same command after writing this report | `ac64e04a31f7667bcff7ccac85b307dff41c0d4ee2b7a0190c59b2cc83adbcee` — matches assigned (unchanged) |
| Base merge impact | `git show 3d768a93 --stat` (64 files); `comm` feature commit vs changed-since-feature; `git diff` on overlap file and conftests; construct/infra diff grep for IAM/env; `git diff 1e834ea7 HEAD -- packages/py-common/README.md docs/demo/…` | only overlap is import-sort-only in `services/identity-access/tests/test_audit_entries.py`; conftests are session-scoped moto fixture refactors preserving fakes/assertions; no IAM/env/secret change in construct; README/demo identical |
| Feature scope | `git show --name-only --format= 1e834ea7` grep for `infra/`, `contracts/`, `agents/`, `apps/`, `scripts/`, `m2m`/`deps`, manifests/lockfiles | none touched by this change |
| Security invariants at HEAD | grep of `db.py` (`fullmatch`, no `$`), `events.py:315/327` ordering, `outbox.py` log extras, `ALLOWLIST`, `sweeper.py` `TABLE_NAME_RE` | all preserved |
| SQL-safety guard | `uv run pytest tests/repo -q` | 8 passed |
| Cross-component outbox contract | `uv run pytest tests/integration/test_shared_outbox_tail_contract.py -q` | 7 passed |
| py-common suite + coverage | `uv run pytest packages/py-common/tests -q --cov=galaxy_common --cov-report=term` | 475 passed; `outbox.py` 100%, `db.py` 91%, package 94% |
| Orchestration convergence pins | `uv run pytest services/orchestration/tests/test_events.py -q` | 29 passed |
| Integration-hub appointment-notification ingress | `uv run pytest services/integration-hub/tests/test_notifications.py -q` | 17 passed |
| Targeted SQL byte-identity + hostile-input tests (5 groups) | project-management, model-registry, party-account, identity-access, product-ordering targeted `-k` runs | all passed (4+6+5+2+6 = 23 passed) |
| Secret pattern scan (redacted) | grep over feature Python files | only test ARN references, test sentinels and a `next_token` type hint; no production hit |
| `eval`/`exec` scan of feature Python | grep over feature file list | none |
| Spec validation | `npx openspec validate refactor-shared-outbox-sweeper --strict` | valid (exit 0) |
| npm production audit | `npm audit --omit=dev` | 0 vulnerabilities |
| Python dependency audit | `uv run --with pip-audit pip-audit` | 1 known vulnerability: `pillow 13.0.0 CVE-2026-137940` (pre-existing; no dependency delta) |
| New-test cloud-call check | imports scan of the two new test files | no cloud/network/subprocess imports; in-memory fakes only |
| log.md receipt check | entries 47–57 | re-test at merged base recorded; digest `ac64e04a…`, testRun `ff285b46…:1`, validation `d96a55ef…:1` |
| Board | `m-3614` acked/replied; inbox `--to security-reviewer --run b85269a3…` empty | verified |

---

## Residual risk and notes

- **Concentration risk (threat-model D-3)** is accepted and mitigated as
  designed: the pre-migration py-common error-matrix suite, the integration
  contract suite and unchanged per-service suites are green at the merged base.
- **Guard residual (SEC-TM-2)** remains by design: lowercase SQL in f-strings
  and indirect construction are outside the regression-prevention contract;
  the helper's fail-closed runtime validation is the backstop and code review
  owns it. Dynamic-operand `.join` is flagged when SQL-shaped.
- **Base merge (`3d768a93`, `04985684`)**: no security-relevant change to this
  change's delivered code or tests. Main-owned perf paths and the infra
  bundling construct are outside this change's scope; spot-checks found no
  credential logging or IAM/env change.
- **Pre-existing repository-wide findings** recorded by the test engineer
  (root pytest duplicate-basename collection, identity-access isort config,
  root ruff, combined `tests/security` and root `tests` tree failures,
  untouched workspace collection gaps) are untouched by this change and remain
  out of scope.
- **Pre-existing dependency advisory (ADVISORY-1)**: `pillow 13.0.0
  CVE-2026-137940` (transitive via `fpdf2` in project-management). No dependency
  file changed; owner `devops-engineer`; advisory `m-3674` posted.
- **Operational note**: the task 4.3 negative-demo scratch file was moved out of
  the repo by the test engineer to the approved temp path
  `/private/var/folders/2q/m9zz4csj0rs2lyfr3_09l1wc0000gn/T/opencode/guard_demo_scratch.py.outside-repo`
  (outside the checkout, not in the digest; no repo impact). External removal
  remains for the director/human; no security finding.
- The `m-3614` body carries the superseded digest `8c9a39e9…` (pre-T-ADV-1);
  this review uses the assigned merged-base digest `ac64e04a…` and test run
  `ff285b46-fe15-4ca3-b505-ecd52c5f0920:1`.

## Verdict rationale

All required threat-model mitigations are implemented and verified in the
delivered code at the merged HEAD, and every check relied on by the prior PASS
was re-run green in the assigned checkout. SEC-TM-1 and SEC-TM-2 are resolved
and closed. The base merge touched only an import-sort line of one test file
and test-harness conftests — no security-relevant change to this change's
delivered code or tests. SQL composition is fail-closed, values remain bound,
generated SQL is byte-identical by goldens, and the guard holds with a
two-entry allow-list. The shared outbox tail adds no secrets/PII to logs,
preserves `assert_no_secrets` ordering, adds no auth/egress/secrets surface and
keeps at-least-once + consumer-dedupe semantics. No blocker, major or new minor
finding → **PASS**.

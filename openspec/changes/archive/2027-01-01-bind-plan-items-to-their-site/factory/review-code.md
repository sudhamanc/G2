# Code review — bind-plan-items-to-their-site

- **Verdict:** **PASS** (0 blocker, 0 major; 2 minor advisory findings)
- **Stage:** review-code · **Run:** `27b17206-1181-4cee-9d9f-c755333380ea` · **Attempt:** 1
- **Change:** `bind-plan-items-to-their-site` · **Base revision:** `8e2f56b6` (HEAD unchanged)
- **Implementation digest:** `834b49865edc1e232240b20e4647a2d4fd0e18d43345414a62a20cc623a8a72b`
  (verified unchanged before and after review against the director's digest)
- **Test run (testRun):** `16a11c8d-3ddb-4cb2-8756-40e3bef24e56:1`
- **Validation receipt:** `35c5034b-18cc-4958-bca4-9a148cb5fafd:1`
- **Reviewer:** code-reviewer

## Summary

The change implements roadmap row 10: every plan item records the site its work is for. One pure
rule (`bound_site` / `bind_item_site` in `services/orchestration/src/orchestration/plan_builder.py`)
is applied after expansion at both insert paths — plan build (`build_plan_for_service_order`) and
amendment-added items (`commands.apply_amendment`). The stored `orchestration_plan_item.site_id`
is written once at creation and never rewritten; reads, the `siteId` filter, the four site-declaring
plan-item events, the manual task and the outbound work payload already consume the stored column
and need no code change (the value now flows). The two contracts receive description-only edits and
`scripts/demo-walking-skeleton.py` drops the retired `processFlowSpecification` assertion and adds a
job-state vocabulary check.

The implementation is small, correct against the spec delta and design, and confined to row 10's
write scope. The source diff is exactly the two call sites plus the pure helpers; `repository.py`,
`item_execution.py`, `reads.py`, `events.py`, `manual_tasks.py`, `router.py`, `domain.py`,
`infra/**`, `services/**/migrations/**`, `packages/**`, `apps/**`, `agents/**`, `simulators/**`
and `CHANGELOG.md` have zero diff against the base. `packages/api-clients/src/generated/orchestration.ts`
is untouched (accepted proposal A7). All 5 requirements / 26 scenarios map to named passing tests.
Verification commands were re-run in the assigned checkout and match the test report.

No blocker or major finding. Two minor advisory wording inconsistencies are recorded below; neither
affects behaviour, tests, security or the verdict.

## Verification evidence (re-run in this checkout)

| Check | Command | Result |
|---|---|---|
| Orchestration suite + coverage | `uv run --directory services/orchestration pytest tests -q --cov=orchestration.plan_builder --cov=orchestration.commands --cov-report=term-missing` | **958 passed, 0 failed**; `plan_builder` 95%, `commands` 92% lines (≥ 80% required) |
| Lint / format / types | `uv run --directory services/orchestration ruff check . && ruff format --check . && mypy --strict src` | **clean** (45 files formatted, 0 mypy issues) |
| Contract/integration/security/demo combined | `uv run pytest tests/contract/test_plan_item_sites.py tests/contract/test_orchestration_contract.py tests/contract/test_orchestration_asyncapi.py tests/integration/test_plan_item_sites.py tests/security/test_plan_item_sites.py tests/contract/test_walking_skeleton_demo.py tests/integration/test_walking_skeleton_demo.py tests/security/test_walking_skeleton_demo.py -q` | **202 passed, 2 skipped** (ephemeral-schemathesis tests; pass under `--with schemathesis` per report) |
| Security combined | `uv run pytest tests/security/test_plan_item_sites.py tests/security/test_orchestration_security.py tests/security/test_secret_scan_gate.py -q` | **75 passed, 1 skipped** (optional `cedarpy` real-Cedar test) |
| Contracts lint | `npx --yes @redocly/cli lint contracts/openapi/orchestration.yaml` / `contracts/asyncapi/orchestration.yaml` | OpenAPI **valid, 0 warnings**; AsyncAPI **valid, 6 pre-existing warnings, 0 errors** |
| OpenSpec | `npx openspec validate bind-plan-items-to-their-site --strict` | **valid** |
| Description-only proof | schema-stripped (`description` removed) deep-equality vs `8e2f56b6` for both orchestration contracts | **identical** for both files (5 description edits only) |
| Write scope | `git diff --name-only 8e2f56b6` | only row 10 files (plus factory-synced `.opencode/agents/*`); `packages/api-clients/.../generated/orchestration.ts`, `infra/**`, migrations: **0 lines** |
| Demo script | `python3 -m py_compile scripts/demo-walking-skeleton.py`; `uv run ruff check scripts/demo-walking-skeleton.py` | **compiles, clean** |
| Retired attribute | `grep -n "processFlowSpecification" scripts/... tests/contract|integration|security/test_walking_skeleton_demo.py docs/...` | **no match** (exit 1) |

Notes on reported test noise: the only warnings are pre-existing Powertools `IdempotencyConfig`
remaining-time and metric-dimension duplicates from the shared harnesses; they are not caused by
this change and are not failures. No test sleeps; fakes, WSGI harnesses, `moto` and the durable
local runner are used, and time is fixed.

## Spec and design conformance

### Requirements / scenarios (5 requirements, 26 scenarios)

All 26 scenarios trace to at least one named passing test in `factory/test-report.md`; the named
functions were spot-checked against the source trees and the suites re-ran green. Coverage by
requirement:

| Requirement | Scenarios | Implemented by | Verified |
|---|---|---|---|
| Every plan item records the site its work is for | R1.1–R1.5 | `bound_site` + call site 1 in `plan_builder.build_plan_for_service_order` (`preview_items = [bind_item_site(item, soi) for item in preview_items]`); insert `:763` unchanged | unit `test_plan_builder.py`, integration, contract, demo |
| An amendment-added item records its site by the same rule | R2.1–R2.4 | call site 2 in `commands.apply_amendment` additions loop; existing items untouched, write-once | unit `test_commands.py`, integration (R2.1–R2.4, V-9) |
| Reads, events, manual tasks and outbound work requests carry the recorded site | R3.1–R3.9 | no consumer code change (delivered reads/events/manual-task/payload already read the stored column); values now present | unit `test_reads/test_events/test_manual_tasks/workflows`, contract, integration, security |
| Stored plans are not rewritten and the dry-run preview does not change | R4.1–R4.4 | no back-fill, no `UPDATE` names `site_id`; `expand()`/`_expand_item` untouched | unit, contract, integration |
| A plan read reports the attributes the plan carries and omits the optional `processFlowSpecification` | R5.1–R5.4 | plan read already omits it; demo script corrected (`processFlowSpecification` expect block + unused `cfs_name` lookup removed, job-state vocabulary check added) | unit, contract, integration, security, demo |

### Design conformance

- `bound_site(branch_site, soi)`: returns `branch_site` when non-`None`; else `sites_of(soi)[0]`
  when the de-duplicated, order-preserving list has exactly one entry; else `None`. Matches ADR-0053
  D1 and design §1 precedence table. `bind_item_site` returns a `dataclasses.replace` copy (never
  mutates the frozen expander item).
- Call site 1 is immediately after `_expand_item`; the bound list feeds every downstream consumer
  keyed by `item_id` (unchanged by `replace`). Call site 2 binds the addition's `preview.items`
  after `expand` so `InvalidSampleError` still fires before binding; the insert loop is unchanged.
- `site_of(soi)` (first `place`, used for `input_values["siteId"]` and the revision diff) is
  unchanged, so build fingerprints and amendment diffs do not move.
- Write-once: `insert_item` is the only writer; verified no repository `UPDATE` names `site_id`
  (`repository.py` zero diff). In-place amend refreshes only `input_fingerprint`/`input_values`;
  the `revisionAmended` audit old/new `siteId` records a `place` change without moving the item row
  (integration R2.3).
- Dry run unchanged: `expand()` and `service-catalog` are untouched (no diff); contract tests assert
  `siteId: null` on every non-fan-out preview item and per-site fan-out expansion.
- Events: only the four site-declaring item events carry `siteId` when stored non-null; fallout,
  jeopardy, milestone and plan-level events never do (unit `test_events.py` V-10 + contract).
- No new endpoint, field, Cedar action, IAM permission, secret, parameter, table, index, DDL,
  migration, mapping or simulator change; idle cost 0; region `us-east-2`.

### Contracts (TMF630 / OpenAPI 3.1 / AsyncAPI 3.0)

- Description-only: `Job.siteId`, `ManualTask.siteId` (OpenAPI) and
  `PlanItemStateChangeEventBody/PlanItemDateChangeEventBody/PlanItemAtRiskEventBody.planItem.siteId`
  (AsyncAPI). Independent schema-stripped deep-equality confirms both files are structurally
  identical to base; versions 1.2.0 / 1.1.0 unchanged; 18 operations, 14 channels, 10 messages,
  every `required`, `type` (`["string","null"]`), enum and `security` unchanged (V-6 test).
- No generated model was hand-edited; generated client untouched (A7).
- Responses/events match contracts; TMF `Error` shape asserted for 400/403 cases; pagination
  headers `X-Total-Count`/`X-Result-Count` asserted 4/4 and 0/0.

## Architecture and standards

- **Orchestration / durable functions:** no durable-execution production code changed
  (`item_execution.py` zero diff); the site is read in `load-context` (delivered); the no-site path
  uses the delivered non-retryable `target-4xx` → one fallout transaction → operator wait, no retry
  loop (unit + integration). No durable operations inside steps.
- **Aurora DSQL:** parameterized SQL only; the site is bound as a `%s` parameter; the `siteId`
  filter predicate remains the existing bound `site_id = %s`. No `jsonb` filtering; no DDL/index;
  no unbounded loop (≤ 500 expanded items, ≤ 100 distinct sites, ≤ 64 chars enforced by the
  delivered expander).
- **Idempotency:** plan `UNIQUE (service_order_id)` + pre-check, revision CAS
  `last_applied_revision_ref`, Powertools `Idempotency-Key`, durable step key unchanged. Tests drive
  duplicate build and duplicate revision (R1.2, R2.4, R4.2) and confirm no write/event.
- **Secrets / logs:** new helpers are pure with no logging; the site is not logged; `assert_no_secrets`
  on envelopes/payloads unchanged; no secret value/token appears in code, tests, docs or the report
  (security V-5 + V-10; secret-scan gate green, 75 passed).
- **Security boundaries:** PM-only principal gets 403 with no site/item/plan data on all six read
  paths (V-1); mass-assignment `siteId` in commands is 400 naming the key and stores nothing (V-11);
  hostile `place` values are 400 `InvalidSample` with zero orchestration rows (V-2); hostile `siteId`
  filter is a bound parameter and > 128 chars is 400 (V-4); hub mapping stays data-only and
  percent-encoded on the registered host (V-7); no IAM/Cedar/dependency change (V-12).
- **Maintainability:** thin, pure helpers beside `site_of`/`sites_of`; no duplicated shared logic; no
  dead code or untracked TODOs; docstrings document the validation coupling (ADV-2). Names readable.

## Tests

- Assert observable behaviour through the real handlers/harnesses and the durable local runner, not
  mocks of the unit under test; expected values are derived independently of the implementation.
- Cover the error/refusal paths (hostile place, > 100 sites, no-site vendor 400 → fallout → retry →
  compensate, 403, mass assignment, over-long filter), the write-once invariant (V-9 asserts no
  `UPDATE` text names `site_id`), and the no-rewrite/duplicate paths.
- Deterministic: fixed time, in-memory fake DSQL/upstream/catalog/hub, `moto` for DynamoDB/simulator
  state, WSGI harnesses; no sleeps.
- Negative guards are non-vacuous (e.g. the dry-run test fails a preview that carries a site; the
  SSRF guard test asserts a blocked host still raises).
- Coverage 95% (`plan_builder`) / 92% (`commands`), above the 80% gate; orchestration aggregate 92%.
- TDD claims in the build/test handoffs are process claims that cannot be replayed from the diff;
  what is verifiable — the named tests exist, assert the claimed behaviour, and would fail without
  the binding (items would store `None` instead of `site-a`/`site-b`/`site-c`/`site-d`) — checks out.

## Performance and cost

No new SQL statement, network call, transaction or index; the binding is an in-memory comparison per
expanded item (one `sites_of` scan). Plan build stays one write transaction; amendment stays one
revision write transaction; zero extra hub/upstream calls (integration NFR tests assert transaction
and call counts). No N+1, no unbounded scan, no always-on resource, idle cost 0.

## Findings

### No blocker or major findings.

| Id | Severity | Disposition | Owner | File:line | Problem | Why it matters | Suggested fix |
|---|---|---|---|---|---|---|---|
| F-1 | minor | advisory | security-reviewer (confirmed with technical-designer via m-5793) | `openspec/changes/bind-plan-items-to-their-site/factory/threat-model.md:214` | Threat-model §8 V-2 lists the bare `..` among place values expected to fail 400 `InvalidSample`, but the same threat model's accepted residual R-7, design D1/ADR-0053 and the delivered `validate_sample` regex `^[A-Za-z0-9._-]{1,64}$` accept `..` with no code change. | Internal contradiction in the security artifact; an auditor could read V-2 as an unmet control. The delivered behaviour and the R-7 tests are correct and consistent with the design/spec. | Reword V-2 to drop bare `..` from the refused list and reference R-7; no code or test change. Already raised as advisory challenge m-5793 to technical-designer. |
| F-2 | minor | advisory | tech-writer (design.md / ADR wording owned by technical-designer) | `docs/demo/bind-plan-items-to-their-site.md:145,229` (also `design.md` §11 and `ADR-0053`) | The no-site path maps payload `siteId: null` to `siteRef: null`; the delivered simulator answers 400 `siteRef is invalid` for an explicit null value, while `siteRef is required` is returned only when the key is absent. The docs/design state the no-site refusal is `siteRef is required`. | Wording mismatch between artifacts and delivered/simulator behaviour; spec R3.8 only requires 400 and fallout, and the tests pin the actual behaviour. A reader could expect the wrong reason string in the demo. | Align wording to say the simulator refuses with 400 naming `siteRef` (`siteRef is invalid` for null, `siteRef is required` for absent); no code change. |

Both findings are non-actionable advisories and accompany PASS. Advisory board messages posted:
m-5809 (F-1, owner security-reviewer), m-5810 (F-2, owner tech-writer).

## Accepted / deferred items (not findings)

- **A7 — generated client comment parity:** `packages/api-clients/src/generated/orchestration.ts`
  repeats the contract descriptions as comments and is outside row 10's writes; it was not edited
  and no behaviour depends on it. Director write-scope decision, unchanged from the proposal.
- **A9 — no back-fill:** plans stored before this change keep NULL sites; the demo builds fresh
  run-suffixed artifacts. Pinned by R4.1/R4.2; correct per spec.
- **V-1 gate-before-query nuance:** the delivered `galaxy_common.policy.authorize` performs the
  identity-directory scope read (`galaxy_common.directory`, UNION ALL) as part of the policy
  decision context; the security test asserts no `orchestration_*` data table is queried before the
  deny. Delivered, unchanged behaviour; acceptable.
- **V-12 deploy-stage leg:** `cdk-nag` synth/release evidence is recorded at task 5.1 (deploy);
  test-stage evidence confirms zero `infra/`, migration, package, app, agent, simulator or generated
  client diff.

## What was done well

- Exactly the two insert call sites changed; the pure helper keeps the whole rule in one place so
  plan build and amendment-added items cannot drift, with no consumer-side rewrite and no DDL.
- Contracts kept strictly description-only with a structural proof; the write scope was respected
  down to the generated client and infrastructure.
- Tests are behaviour-focused, deterministic and cover the failure, duplicate and authorization
  paths, including non-vacuous negative guards (dry-run, SSRF, write-once `UPDATE` scan).
- The demo script correction is minimal and adds no API call (request budget unchanged); the retired
  attribute is removed from script, tests and docs consistently.

## Board threads

- Replied to and acknowledged the forwarded test-stage `review-request` threads: **m-5706**
  (m-5607 `test_reads.py` injection-bound assertion fix — verified) and **m-5792** (test-stage
  files — verified, PASS). Replies m-5807/m-5808.
- Advisory challenge **m-5793** (`..` V-2 wording) is addressed to technical-designer; not a
  blocker, referenced in F-1.
- Advisory messages posted: **m-5809** (F-1), **m-5810** (F-2).
- No open blocker/major thread remains for this review.

# Security review — bind-plan-items-to-their-site

- **Stage:** review-security (mode `code`, after tests pass) · **Run:** `62662937-4ee9-4904-81ef-cfeeb6dd9a24` · **Attempt:** 1
- **Verdict: PASS** — 0 blocker, 0 major, 2 minor advisories and 1 nit (advisory disposition, non-blocking).
- **Assigned digest (= checkout snapshot, verified before and after the review):** `834b49865edc1e232240b20e4647a2d4fd0e18d43345414a62a20cc623a8a72b`
- **testRun:** `16a11c8d-3ddb-4cb2-8756-40e3bef24e56:1` · **validationRun:** `35c5034b-18cc-4958-bca4-9a148cb5fafd:1`
- **Base revision:** `8e2f56b6` (HEAD unchanged; specialists do not commit)
- **Inputs reviewed:** `factory/threat-model.md` (V-1…V-12, R-1…R-7, ADV-1…ADV-3), `proposal.md`, `design.md` (HLD Security, Detailed design §1–§14, esp. §9 Security and IAM, §11 Error model), `specs/orchestration/spec.md`, `tasks.md`, `factory/test-report.md`, `docs/adr/0053-plan-item-site-binding-at-creation.md`, AGENTS.md §2.1–§2.5/§7/§8.6, the full working-tree diff against `8e2f56b6` and the new untracked files.
- **Board:** `board threads --open --to security-reviewer --change bind-plan-items-to-their-site --run 62662937-…` → none. No thread was forwarded in this assignment. Open challenge `m-5793` (`@technical-designer`, minor, V-2 vs R-7 wording) is read and recorded in §6 (nit N-1); it is not addressed to this run and no reply was posted.

---

## 1. Verdict summary

The change adds **one data flow** (the service order item's site bound at plan-item creation) and **no** entry point, trust boundary, route, event type, callback path, mapping, connector, agent/MCP tool, UI surface, AWS resource, IAM/Cedar statement, secret, parameter, table or index. Every hop of that data flow is gated by a **delivered** control that the implementation leaves intact, and the two production edits (`plan_builder.py`, `commands.py`) are a pure string comparison plus a `dataclasses.replace` copy:

- **Bound value is validated upstream data, never caller-supplied.** `bound_site` (`services/orchestration/src/orchestration/plan_builder.py:222`) returns the expander's fan-out branch site or `sites_of(soi)[0]` when the de-duplicated list has exactly one entry, else `None`; `bind_item_site` (`:240`) returns a copy via `replace`. Both call sites (`plan_builder.py:615`, `commands.py:1080`) run **after** `expand(..., Sample.of(sites_of(soi)))`, whose `validate_sample` (`packages/fulfillment-dsl/src/galaxy_fulfillment_dsl/expand.py:120-128`) enforces `^[A-Za-z0-9._-]{1,64}$`, uniqueness, `MAX_SITES = 100` (`:39`) and `MAX_EXPANDED_ITEMS = 500` (`:163-164`), raising `InvalidSampleError` → 400 `InvalidSample` before any row or outbox row exists. Command payloads stay closed Pydantic models (`extra="forbid"`), so a request body cannot carry a `siteId` (V-11).
- **Stored once through a bound parameter.** Both paths pass `site_id=` into `repository.insert_item` (`plan_builder.py:791`, `commands.py:1231`), which executes the positional `%s` `INSERT` (`repository.py:1488`); `rg -U "UPDATE orchestration_plan_item[^;]*site_id"` (and the manual-task equivalent) returns **no match** in `repository.py` — write-once is enforced by the access pattern (V-9). The `siteId` collection filter is the bound predicate `site_id = %s` (`repository.py:562`) behind the 128-char bounded `_text_filter` (`reads.py:83,384`).
- **Authorization is unchanged and fails closed.** Every read handler calls `_authorize_view` before any query; the Cedar permit (`infra/lib/identity-stack.ts:375-378`) is `orderOperations` or `integrationEngineer` only, `customerProjectManager` deliberately absent (`:371`); VP outage → 503, deny → 403 TMF `Error` with no site/item/plan data. The V-1 security test proves six read paths return 403 naming `viewOrchestrationData` and execute **no `orchestration_*` SQL** (gate before query) — the only SQL is the delivered identity-directory scope read in the policy decision context.
- **Secret handling unchanged.** `assert_no_secrets` still runs on the full outbox envelope (`events.py:420`) and on callback payloads, fallout payloads, manual-task characteristics and `external_refs` (`item_execution.py:746,1002,1430,1880,1973`). No new logger exists in `plan_builder.py`; the change adds no secret read, write, log or payload field, and the site is an identifier, never a credential. The secret-shaped-site fail-closed edge (R-2 / ADV-1) is now pinned by a test.
- **Outbound path unchanged.** `invoke.py` still quotes substituted path/query values with `quote(value, safe="")` (`:485,534`) and validates the fully-substituted URL against the registered host through `ssrf.validate_url` (`:271-277`); the site rides only as a payload value mapped by the fixed JSONata expression (no new host, mapping or payload-derived `systemId`/`operation`). Callback receiver HMAC + 5-minute replay window (`receiver.py:49,116,124-125`) untouched.
- **No infrastructure, dependency or contract-schema change.** `git diff 8e2f56b6 --name-only -- infra services/orchestration/migrations packages apps agents simulators CHANGELOG.md` is **empty**; `contracts/{openapi,asyncapi}/orchestration.yaml` carry description-only edits (verified: 5 description lines, no type/`required`/enum/operation/security/version change); `packages/api-clients/src/generated/orchestration.ts` is untouched. `cdk synth` exits 0 with `AwsSolutionsChecks` registered (`infra/bin/galaxy.ts:63`) and **zero** cdk-nag findings.
- **The demo script change is read-only and adds no credential, host or API call**: it removes the retired `processFlowSpecification` assertion, keeps the existing plan read's embedded `job[]`, and adds one item-state membership check (read-only, pinned by `tests/security/test_walking_skeleton_demo.py`).

The threat model's required mitigations are therefore **all implemented and verified (yes)**; the only open items are advisory (a pre-existing moderate `pillow` advisory with no fix version, and two documentation/wording nits).

---

## 2. Evidence and digest verification

| Item | Value |
|---|---|
| Assigned digest | `834b49865edc1e232240b20e4647a2d4fd0e18d43345414a62a20cc623a8a72b` |
| `evidence digest bind-plan-items-to-their-site` before review | `834b49865edc1e232240b20e4647a2d4fd0e18d43345414a62a20cc623a8a72b` (matches) |
| `evidence digest bind-plan-items-to-their-site` after review | `834b49865edc1e232240b20e4647a2d4fd0e18d43345414a62a20cc623a8a72b` (identical) |
| Test receipt `16a11c8d-3ddb-4cb2-8756-40e3bef24e56:1` digest | `834b4986…` (equal to the checkout digest) |
| `changed` vs `8e2f56b6` outside the change's declared surfaces | none — no file under `infra/`, `services/orchestration/migrations/`, `packages/`, `apps/`, `agents/`, `simulators/`, `docs/architecture/` or `CHANGELOG.md`; the only files touched are the two production modules, the unit/contract/integration/security tests, `scripts/demo-walking-skeleton.py`, the two description-only contracts, the three docs pages, the untracked ADR/demo page and the change's own `openspec/changes/…` artifacts |
| Only write made by this review | `openspec/changes/bind-plan-items-to-their-site/factory/review-security.md` |
| Board threads addressed to this run | none (checked at start and before handoff) |

`npm --prefix infra run synth` writes only git-ignored `infra/cdk.out`; `git status --short` is otherwise unchanged by this review.

---

## 3. Checks run in this checkout (independent of the reports)

Commands were run from the checkout root, each as its own command. No secret value was printed; outputs below are summarized without values.

| # | Check / inspection | Result |
|---|---|---|
| 1 | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest bind-plan-items-to-their-site` before and after review | **PASS** — `834b4986…` both times = assigned digest |
| 2 | `uv run pytest tests/security/test_plan_item_sites.py tests/security/test_orchestration_security.py tests/security/test_secret_scan_gate.py -q` | **PASS** — 75 passed, 1 skipped (optional `cedarpy` real-Cedar leg) |
| 3 | `uv run --directory services/orchestration pytest tests -q` | **PASS** — 958 passed, 0 failed |
| 4 | `uv run pytest tests/contract/test_plan_item_sites.py tests/contract/test_orchestration_contract.py tests/contract/test_orchestration_asyncapi.py tests/integration/test_plan_item_sites.py tests/security/test_plan_item_sites.py tests/contract/test_walking_skeleton_demo.py tests/integration/test_walking_skeleton_demo.py tests/security/test_walking_skeleton_demo.py -q` | **PASS** — 202 passed, 2 skipped (`schemathesis` ephemeral-import modules; covered by check 5) |
| 5 | `uv run --with schemathesis pytest tests/contract/test_plan_item_sites.py tests/contract/test_orchestration_contract.py tests/contract/test_orchestration_asyncapi.py -q` | **PASS** — 116 passed, 0 skipped |
| 6 | `npm audit --omit=dev` (root lockfile; npm workspaces) | **PASS** — `found 0 vulnerabilities` |
| 7 | `uv run --with pip-audit pip-audit --skip-editable` (workspace venv, `uv.lock` frozen) | **1 known vulnerability** — `pillow 13.0.0`, `CVE-2026-137940` / `GHSA-rr9w-vmjp-9cg9`, MODERATE (CWE-190, local SIGFPE in `ImageMath`), **no fix version available**; pre-existing transitive dep via `fpdf2 2.9.0` in `services/project-management` (untouched by this change, unreachable from the changed orchestration paths) — advisory S-1 |
| 8 | `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` over the changed production, script and new test files | **PASS (reviewed)** — hits are parameter names, identifiers and pre-existing script helpers only; no literal credential, bearer token, key id or ARN value |
| 9 | `git diff 8e2f56b6 --name-only -- infra services/orchestration/migrations packages apps agents simulators CHANGELOG.md` | **PASS** — empty |
| 10 | `rg -n -U "UPDATE orchestration_plan_item[^;]*site_id\|UPDATE orchestration_manual_task[^;]*site_id" services/orchestration/src/orchestration/repository.py` | **PASS** — no match (write-once); `site_id` occurrences are column lists, the `INSERT` parameter and the `WHERE` predicate `site_id = %s` (`:562`) |
| 11 | `npm --prefix infra run synth` (with `AwsSolutionsChecks` registered at `infra/bin/galaxy.ts:63`) | **PASS** — exit 0, `Successfully synthesized`, 0 `AwsSolutions-*` findings, no validation-failure line |
| 12 | `npx openspec validate bind-plan-items-to-their-site --strict` | **PASS** — valid |
| 13 | Read of `plan_builder.py` (`bound_site` `:222`, `bind_item_site` `:240`, call site `:615`, insert `site_id` `:791`), `commands.py` (binding `:1080`, insert `site_id` `:1231`), `expand.py` (`MAX_SITES` `:39`, `MAX_EXPANDED_ITEMS` `:40`, `_SITE_RE` `:41`, `validate_sample` `:120-128`, `expand` `:137,163-164`), `reads.py` (`_MAX_FILTER_LEN` `:83`, `_text_filter` `:384`), `repository.py` (`site_id` bound predicate `:562`, positional insert `:1488`, `:1789`) | **PASS** — matches design §1/§9 and threat-model mitigations |
| 14 | Read of delivered unchanged controls: `events.py` `assert_no_secrets` (`:420`); `item_execution.py` guards (`:746,1002,1430,1880,1973`); `invoke.py` (`quote(value, safe="")` `:485,534`, `ssrf.validate_url` `:271-277`); `receiver.py` (`REPLAY_WINDOW_S = 300` `:49`, timestamp window `:116`, `hmac.compare_digest` `:124-125`); `identity-stack.ts` (`orchestrationCommandAccess` `:365`, `orchestrationReadAccess` `:375-378`, PM absent) | **PASS** — fail-closed authorization, SSRF guard, callback replay protection and secret guards intact |
| 15 | Diff review of `scripts/demo-walking-skeleton.py` (read-only plan check, no new credential, host, API call or secret handling; output ids/states only) and of `docs/**` edits (no secret, token, ARN or credential value) | **PASS** — no new security surface; docs carry secret **names** only |
| 16 | Diff review of the changed test files for weakened assertions (`git diff 8e2f56b6 -- … \| grep -E "^-.*(assert\|expect\|…)"`) | **PASS** — 8 removed `assert` lines, all accounted for: the `m-5607` UNION narrowing (verified below), the retired `processFlowSpecification`/demo plan-view lines replaced by stronger site/state/vocabulary assertions, and one unused import |
| 17 | `m-5607` narrowing in `services/orchestration/tests/test_reads.py:477` (`test_filter_injection_as_a_valid_length_value_is_bound`) | **PASS** — not weakened: every executed statement is still asserted free of the injection string; plan-collection statements carrying a bound param are asserted `UNION`-free and to carry the injection as a parameter; the sole `UNION` statement allowed must be the fixed identity-directory scope query (`identity_customer_assignment` / `identity_user_group_member`, `UNION ALL`) and may not carry the caller's value |
| 18 | `git status --short` and untracked-file listing vs the change's declared writes | **PASS** — all product/test/doc writes are inside row 10's `Writes` plus the design-stage ADR/demo page and the change's `openspec/changes/…` artifacts; the `.opencode/agents/*.md` edits are the factory's per-change permission sync (director-managed; they only add per-change allow rules scoped to this change's artifacts — no product effect, §9) |
| 19 | Operator-gated live evidence (dev release, `smoke-test.mjs`, live demo, leg 5 + `perf`, `cdk-nag` at deploy) | **SKIP** — pending at task 5.1; **not claimed** as passed. Only the offline synth leg was run here (§3 row 11) |

No check FAILed. No secret value was printed.

---

## 4. Threat-model §8 verification items (V-1…V-12) confirmed against tests and code

| Item | Independent confirmation in this review | Result |
|---|---|---|
| **V-1** PM learns no site; Cedar names `viewOrchestrationData`; gate before query | `tests/security/test_plan_item_sites.py::test_threat_model__v1__…` (6 read paths, 403 TMF `Error`, no `siteId`/item/plan data, action `viewOrchestrationData`, no `orchestration_*` SQL); `identity-stack.ts:375-378` permit excludes the PM; check 2 green | **Verified** |
| **V-2** Hostile/invalid place values refused 400 `InvalidSample`, zero rows | `tests/security/test_plan_item_sites.py::test_threat_model__v2__…` (7 hostile values) and `…more_than_one_hundred_distinct_sites…`; `tests/integration/test_plan_item_sites.py::test_threat_model__v2__…`; `test_commands.py` invalid-added-site case; `expand.py:39-41,120-128;163-164`. Bare `..` accepted by the grammar per R-7 — wording nit N-1 | **Verified** (with N-1) |
| **V-3** Binding is pure and never unvalidated | `test_plan_builder.py::…bind_item_site_is_pure_and_keeps_every_other_field`, `…bound_site_rule_precedence`; `test_commands.py::…stored_site_comes_from_the_validated_expanded_sample`; code `plan_builder.py:222-243,615`; `commands.py:1080` | **Verified** |
| **V-4** Hostile `siteId` filter bound or refused; > 128 chars 400 | `tests/security/test_plan_item_sites.py::test_threat_model__v4__…` (both collection routes; `site_id = %s` bound params hold the hostile value, SQL text does not; 129-char → 400 `InvalidInput`); `reads.py:83,384`; `repository.py:562` | **Verified** |
| **V-5** No site in logs; no secret in payloads/events | `tests/security/test_plan_item_sites.py::test_threat_model__v5__…` (build path log capture, four site-declaring envelopes through `assert_no_secrets`, outbound payload shape, secret-shaped site fails closed with no outbox row); `services/orchestration/tests/test_events.py::…log_hygiene…`, `…secret_shaped_site_id_fails_closed…`; `events.py:420`; `plan_builder.py` has no logger | **Verified** (ADV-1 pinned) |
| **V-6** Description-only contract edit | `tests/contract/test_plan_item_sites.py::…changed_no_schema_operation_parameter_security_or_version` (18 operations each still `bearerJWT`, versions 1.2.0/1.1.0); my diff read confirms 5 description lines only; check 5 green | **Verified** |
| **V-7** Hub mapping data-only and encoded; registered host; SSRF guard | `tests/security/test_plan_item_sites.py::test_threat_model__v7__…` ×2 (source + engine: mapped body `siteRef: site-a`, `?siteRef=site-a`, `quote(value, safe="")` encoding of a hostile value, SSRF guard blocks `169.254.169.254`, no payload-derived `systemId`/`operation`); `tests/integration/test_plan_item_sites.py::test_threat_model__v7__…`; `invoke.py:269-277,485,534` | **Verified** |
| **V-8** No-site refusal path: `target-4xx` non-retryable → fallout, one task, no `siteId` on fallout event, no retry loop | `services/orchestration/tests/workflows/test_item_execution.py::…no_site_item_sends_null_and_falls_out`, `…operator_retry_reruns_with_new_attempt_and_key`, `…pre_ponr_compensate…`, `…empty_saga_compensate…`; `tests/integration/test_plan_item_sites.py` R3.8 legs; check 3 green | **Verified** |
| **V-9** Write-once: no `UPDATE` names `site_id` | `test_plan_builder.py::…no_update_names_site_id`, `test_commands.py::…no_update_names_site_id_across_the_amendment_paths`, `test_item_execution.py::…refresh_input_fingerprint_writes_only_build_inputs`, integration R2.1/R2.3/R2.4/R3.8 legs; my `rg -U` on `repository.py` returned no match (check 10) | **Verified** |
| **V-10** Event payload discipline | `test_events.py::…non_site_events_never_carry_site_id`, R3.4/R3.5 tests; `tests/contract/test_plan_item_sites.py`; `tests/contract/test_orchestration_asyncapi.py` green under check 5 | **Verified** |
| **V-11** Mass assignment refused 400 naming the key, stores nothing, no outbox row | `tests/security/test_plan_item_sites.py::test_threat_model__v11__…` (trigger + amendment) and `tests/integration/test_plan_item_sites.py::test_threat_model__v11__…`; existing `test_orchestration_security.py` mass-assignment case green in check 2 | **Verified** |
| **V-12** No IAM/boundary change | `tests/security/test_plan_item_sites.py::test_threat_model__v12__…` (git diff empty for `infra`, migrations, packages, apps, agents, simulators, `CHANGELOG.md`); my check 9 independent; `cdk synth` exit 0 with 0 cdk-nag findings (check 11); **deploy-stage leg (release + `smoke-test.mjs` + `cdk-nag` at deploy) pending at task 5.1 — recorded as pending, NOT claimed passed** | **Verified (test + offline synth); deploy leg pending, not claimed** |

---

## 5. Required mitigations verified in code (threat-model §6 / §5)

| Control | Verified? | Where |
|---|---|---|
| `viewOrchestrationData` / `orchestrationCommand` Cedar gates fail-closed, PM excluded | **Yes** | `infra/lib/identity-stack.ts:365,371,375-378` (unchanged); `_authorize_view` before every query; V-1 test (no `orchestration_*` SQL on deny) |
| Bound-parameter SQL only (filter + inserts); no f-string/concatenation in changed paths | **Yes** | `reads.py:384`; `repository.py:562,1488,1789`; `plan_builder.py:791`; `commands.py:1231`; no SQL in `bound_site`/`bind_item_site` |
| Expander regex whitelist, `MAX_SITES`, `MAX_EXPANDED_ITEMS`, uniqueness | **Yes** | `expand.py:39-41,120-128,137,163-164` (unchanged); 400 `InvalidSample` before any row |
| No site value in logs; `description`/`siteId` not logged | **Yes** | `plan_builder.py` has no logger; `commands.py` logs ids/failure type; V-5 log-capture test |
| `assert_no_secrets` on envelopes, callback/fallout payloads, `external_refs`, manual-task characteristics | **Yes** | `events.py:420`; `item_execution.py:746,1002,1430,1880,1973` (unchanged); ADV-1 fail-closed test |
| Hub SSRF guard (private/link-local/metadata blocked; host pinned to registry entry) | **Yes** | `invoke.py:269-277`; `ssrf.validate_url` (unchanged); V-7 test proves the guard is not vacuous |
| `quote(value, safe="")` on path/query substitution; site never a URL host or path | **Yes** | `invoke.py:485,534`; V-7 source/engine tests; R-7 test (`siteRef=..` stays a query value) |
| JSONata mapping data-only (site is a value, never part of the expression) | **Yes** | V-7 tests evaluate the real `cosmos-activate-req` expression; no mapping change |
| Write-once site (no `UPDATE` names `site_id`; duplicates write nothing) | **Yes** | check 10; V-9 tests; `UNIQUE (service_order_id)` + revision CAS (unchanged) |
| Callback spoofing/replay protected (HMAC-SHA256, `compare_digest`, 5-minute window) | **Yes (unchanged)** | `receiver.py:49,116,124-125`; no callback field/endpoint added |
| Mass assignment refused | **Yes** | closed Pydantic payloads `extra="forbid"`; V-11 tests |
| Unsafe deserialization / `eval` / command injection | **Yes** | no `eval`/`exec`/`subprocess` in the changed modules; JSON bodies via Pydantic; JSON columns via `json.dumps` |
| No new IAM/secret/infra/resource; least privilege unchanged | **Yes** | check 9 (empty diff), check 11 (`cdk synth` 0 nag) |
| Description-only contracts; generated client untouched | **Yes** | diff read (5 description lines); V-6 test; V-12 test (`packages/` empty) |
| Agent/MCP tool allowlists, side-effect confirmation, untrusted tool output | **N/A** | no agent, MCP tool, prompt or eval changed (design §7); the site in `GET /job` tool output is a 64-char `[A-Za-z0-9._-]` token from order data |
| Frontend: no token in persistent storage, no unsafe HTML | **N/A** | `apps/**` unchanged |
| Demo script: no new credential/host/API call; read-only on plan read | **Yes** | diff read; `tests/security/test_walking_skeleton_demo.py` (plan check segment read-only, no `get_secret_value`, no url/host, `_plan_summary` whitelists fields, sentinel secret absent) |

---

## 6. Findings

| Id | Severity | Disposition | File:line | Explanation | Fix guidance | Owner |
|---|---|---|---|---|---|---|
| **S-1** | `minor` (moderate upstream advisory) | **advisory** | `uv.lock:1973-1976` (transitive `pillow 13.0.0` via `fpdf2 2.9.0`, `services/project-management/pyproject.toml:12`) | `pip-audit` reports `CVE-2026-137940` / `GHSA-rr9w-vmjp-9cg9` (MODERATE, CWE-190, local SIGFPE in `ImageMath` divide/modulo on an untrusted mode-`I` TIFF image; no fixed release available, `last_affected 13.0.0`). Pre-existing, not introduced by this change (no dependency or lockfile change in the diff), and not reachable from the changed orchestration paths (no image parsing in `services/orchestration`). | Track the upstream fix when Pillow publishes one and bump via the lockfile (`uv lock`); no change for this change. Not a release blocker at moderate severity with no fix available. | `devops-engineer` (dependency hygiene, follow-up) |
| **S-2** | `nit` | **advisory** | `openspec/changes/bind-plan-items-to-their-site/factory/threat-model.md:214` (V-2 wording) vs `:205` (R-7) | The threat model's §8 V-2 list includes the bare `..` among values expected to be refused, while §7 R-7 (and design D1/ADR-0053 and the delivered `_SITE_RE = ^[A-Za-z0-9._-]{1,64}$`) accept `.` and `..` as grammar-valid, with no code change. The shipped code and tests are consistent with R-7 (the R-7 test pins `siteRef: ".."` as a query value on the registered host); no test asserts `..` is refused. Wording only; no security effect. Covered by open challenge `m-5793` (`@technical-designer`, minor). | At the next threat-model touch, reword V-2 to exclude bare `.`/`..` and cross-reference R-7 (threat-model artifact owned by `security-reviewer`); no product or test change. | `technical-designer` (design wording) / `security-reviewer` (threat-model text) |
| **S-3** | `nit` | **advisory** | `scripts/demo-walking-skeleton.py:195-208` (added `PLAN_ITEM_STATE_VOCABULARY`), `:2980-2992` (membership assertion), `services/orchestration/tests/test_reads.py:477-500` (m-5607 narrowing) | Two record-keeping notes, no defect: (a) the corrected plan check prints site ids in its decomposition detail (`sites=site-a,site-b,site-c`), unchanged from base and already visible in the admin-token plan read / dry-run output — not a new disclosure; (b) the `m-5607` narrowing of the no-UNION assertion is verified not to weaken the bound-parameter/no-injection check (see §3 row 17). | None — recorded for traceability only. | `test-engineer` (record only) |

No blocker or major finding. All three are advisory and do not block PASS.

---

## 7. Residual risks R-1…R-7 re-confirmed

| Id | Re-confirmed? | Evidence |
|---|---|---|
| **R-1** No index on `orchestration_plan_item.site_id`; `GET /job?siteId=` scans typed column | **Yes, accepted** | unchanged; no DDL diff (check 9); paging bounds; only authorized roles reach it (V-1); inherited `perf` run pending at task 5.1 |
| **R-2** `assert_no_secrets` not applied to the outbound `/invoke` payload; secret-shaped site trips the event-envelope guard fail-closed | **Yes, accepted and pinned** | `tests/security/test_plan_item_sites.py::test_threat_model__v5__…` raises `SecretLeakError` with no outbox row for a synthetic `AKIA…`-shaped site (ADV-1) |
| **R-3** Multi-site/no-site items fail at the vendor into fallout, one task per item, no automatic loop | **Yes, accepted** | V-8 tests (non-retryable `target-4xx`, one open task, operator retry attempt+1, no loop) |
| **R-4** `site_id` in durable step results (`load-context`) and execution history | **Yes, accepted** | order data, not secret/PII; same class as delivered `serviceOrderItemId`/`serviceCharacteristic`; durable history is a private AWS resource |
| **R-5** `orderOperations`/`integrationEngineer` read every order's plans (site visible to those roles) | **Yes, accepted** | delivered role model, unchanged by this change; PM excluded (`identity-stack.ts:375-378`); V-1 test |
| **R-6** Dry-run preview shows `siteId` null on non-fan-out items while the real plan records a site | **Yes, accepted** | deliberate spec decision (D4/ADR-0053); contract/integration dry-run tests green (check 4) |
| **R-7** `.`/`..` (and dots/hyphens) are grammar-valid site ids; never a URL host or path | **Yes, accepted and pinned** | `tests/security/test_plan_item_sites.py::test_threat_model__r7__…`; no mapping uses `pathParams` for the site; `quote(value, safe="")` still applies to any future query/path substitution |

---

## 8. Claims from the accepted build/test handoffs checked (not taken on trust)

| Claim | Verified? | Evidence |
|---|---|---|
| `item_execution.py`/`repository.py` unchanged vs base | **Yes** | `git diff 8e2f56b6 --name-only` shows neither; only `commands.py`/`plan_builder.py` in `services/orchestration/src` |
| TDD entries 1.1–1.4 unit/workflow tests red-then-green, production files unchanged after | **Partially verifiable by security review** — the suites are green and the production diff is exactly the two call sites + helper; the red-then-green history is the test stage's record, not re-runnable without the reverted code | check 3 (958 passed), diff read |
| `m-5607` root cause (`test_reads.py:477` narrowed no-UNION assertion) fixes the pre-existing failure without weakening the injection check | **Yes** | §3 row 17; `m-5607` status `fixed` (state read only) |
| V-1 allows the delivered identity-directory scope read and asserts no `orchestration_*` table is queried | **Yes** | §4 V-1; test asserts `"orchestration_" not in sql` |
| Bare `..` accepted by the delivered expander although V-2 wording lists it; residual R-7 pinned by test | **Yes** | §6 S-2; R-7 test passes; `m-5793` read |
| Cosmos simulator answers `siteRef is invalid` for explicit null siteRef (absent key → `siteRef is required`) | **Yes** | integration R3.8 test asserts delivered behavior; no spec conflict (400 + fallout is what R3.8 requires) |
| Generated client comment parity (A7) outside row 10; no back-fill of NULL sites (A9) | **Yes** | `packages/` diff empty (check 9); V-12 test; R4.1/R4.2 tests green |
| `test_secret_scan_gate.py` green with the workspace venv synced | **Yes** | check 2 (75 passed, 1 optional-cedarpy skip) |
| No secret or token in the test report or the new/changed test files | **Yes** | check 8 reviewed; the sentinel is a synthetic, non-real `AKIA…`-shaped fixture key identical to the pre-existing convention at `packages/agent-tracing/tests/test_masking.py:77` (no real credential) |

---

## 9. Scope notes and exclusions

- **Not claimed:** the live dev release (`node scripts/release.mjs apply --target=dev`), `node scripts/smoke-test.mjs`, the live demo run, leg 5/`perf`, and the `cdk-nag` result **at deploy** are operator-gated at task 5.1. Only the offline `cdk synth` (exit 0, 0 findings) was run in this review. V-12's deploy leg is recorded as pending, not passed.
- **No agent/MCP/UI surface** in this change; the agent/MCP and frontend checklist items are N/A (verified by the empty `apps/**`, `agents/**` diff).
- **`.opencode/agents/*.md` working-tree edits** (11 files) are the factory director's per-change permission sync (adding per-change allow rules for `design.md`, `proposal.md`, `specs/*/spec.md`, `tasks.md`, `factory/review-security.md`, `factory/threat-model.md`, `factory/test-report.md`, `factory/deploy-report.md`, `factory/review-code.md`, and scoped factory shell allows). They are factory scaffolding, outside Galaxy product code, and carry no product security effect; recorded here for scope transparency.
- **Writing scope respected:** this review wrote only `openspec/changes/bind-plan-items-to-their-site/factory/review-security.md`. No product, test, doc, infra or contract file was modified. Synthesized `infra/cdk.out` is git-ignored and does not change the digest.
- **Board:** no thread is addressed to this run; no reply, verification, or closure was performed on other agents' threads (`m-5793` stays with its owner). No challenge or red-flag is raised by this review: no blocker or major finding exists.

---

## 10. Verdict

**PASS.** The shipped implementation meets every required mitigation in the threat model and the project's security standards (AGENTS.md §8.6/§7), with no blocker or major finding and no new mitigation needed. The single new data flow — the upstream site bound at plan-item creation — is constrained to a validated identifier by the delivered expander, written once through a bound-parameter `INSERT` that no `UPDATE` rewrites, read only behind the fail-closed `viewOrchestrationData` Cedar gate that excludes the customer project manager, carried on the four events that already declare it under the unchanged `assert_no_secrets` envelope guard, and sent to a registered system only through the unchanged hub SSRF guard and URL-encoded data-only mapping. No infra, IAM, secret, schema, UI, agent or generated-client surface changed; `cdk synth` is clean. Verification items V-1…V-11 are independently confirmed against tests and code; V-12 is confirmed for the test-stage and offline-synth evidence with its deploy-stage leg recorded as pending at task 5.1. Residual risks R-1…R-7 are re-confirmed as accepted and bounded. Two advisory minors and one nit (S-1…S-3) carry no release impact. Digest `834b49865edc1e232240b20e4647a2d4fd0e18d43345414a62a20cc623a8a72b` unchanged before and after the review; testRun `16a11c8d-3ddb-4cb2-8756-40e3bef24e56:1` echoed.

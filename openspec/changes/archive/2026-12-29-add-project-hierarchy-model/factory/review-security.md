# Security review — add-project-hierarchy-model (cycle 3)

- **Change:** `add-project-hierarchy-model`
- **Stage:** review-security (after tests passed; cycle-3 re-review of the
  whole change vs base, including the SEC-5/SEC-6/SEC-7 fix round)
- **Reviewer:** security-reviewer
- **Run:** `b33862cb-7626-434b-ad2e-fd715e585c0b` (attempt 1)
- **Scope:** everything in the working tree relative to base
  `a56c4409271b7ed4b755e19746d733bcab3363e6` — 67 modified tracked files + 81
  new untracked implementation/test/migration/UI files (excluding board
  records), including the cycle-3 fix round: SEC-5
  (`services/product-ordering/src/product_ordering/{accept,validation}.py`,
  `tests/test_umbrella_revisions.py`), SEC-6 (`design.md`,
  `contracts/openapi/product-ordering.yaml`), SEC-7
  (`services/project-management/src/project_management/projection.py`,
  `tests/test_projection_hierarchy.py`), and the re-test additions
  (`tests/contract/test_product_ordering_contract.py`,
  `tests/integration/test_project_hierarchy_dev.py`,
  `factory/test-report.md`). `factory/review-security.md` is the only file
  this run writes.
- **Inputs:** `factory/threat-model.md`, `factory/test-report.md` (security-loop
  re-test), `design.md` (revision customer rule amendment, Security and IAM),
  `proposal.md`, the three spec deltas, the four contracts,
  `contracts/openapi/simulators/cpq.yaml`, ADR-0034/0035/0036, `tasks.md`,
  `factory/log.md`, AGENTS.md, `docs/architecture/architecture-brief.md`, the
  changed code (including the prior cycle-1/cycle-2 reports and the
  `review-request` carry-forwards).
- **Validation receipt:** `f6828b61-48cc-4b66-bea8-465da2cdea13:1` (unchanged)
- **Implementation digest (before review):**
  `3af2042783c90939791586ee33f88a17b6aadf6269b4ee1382d4db4f99d76764`
- **Implementation digest (after review):**
  `3af2042783c90939791586ee33f88a17b6aadf6269b4ee1382d4db4f99d76764`
  (matches the assigned digest; no implementation file changed during review)
- **Test run echoed:** `53a26307-4a45-4121-95fb-f2f662bf4284:1`
- **Verdict:** **PASS** — **SEC-5 (cycle-2 major) verified fixed**; SEC-6 and
  SEC-7 verified fixed; no new blocker or major finding. Five advisory minors
  carried/recorded: SEC-8 (the test report's SEC6-ORDER — umbrella-revision
  guard ordering) and the carried SEC-1..SEC-4. All other threat-model
  mitigations and all six code-review carry-forwards re-verified against the
  amended design, contracts and implementation.

> No board messages were created: the assignment declares `board: none` and is
> read-only except this report. The inbox check
> (`board threads --open --to security-reviewer --change add-project-hierarchy-model
> --run b33862cb-…`) returned no open threads at start; the findings below are
> carried in this report and the JSON handoff for the director to route.

## 1. Checks performed in this assignment (fresh evidence)

| # | Check | Command / inspection | Result |
|---|---|---|---|
| 1 | Implementation digest (before) | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-project-hierarchy-model` | PASS — `3af20427…d76764` (matches assignment) |
| 2 | Dependency audit (npm, prod) | `npm audit --omit=dev` | PASS — “found 0 vulnerabilities” |
| 3 | Dependency audit (Python, prod) | `uv export --frozen --no-dev --all-packages --no-emit-project --no-hashes` (editable lines stripped) piped into `uvx pip-audit -r … --format json` | PASS with 1 moderate: `pillow 13.0.0` `CVE-2026-137940` (55 prod deps; see SEC-2). No high or critical. |
| 4 | Lockfile drift vs base | `git diff --name-only a56c4409 -- uv.lock package-lock.json` | PASS — empty (no dependency change in the change) |
| 5 | CDK synth + cdk-nag | `npm run synth --workspace @galaxy/infra` (`cdk synth --quiet`; `AwsSolutionsChecks` fails synth on nag errors) | PASS — “Successfully synthesized” to `infra/cdk.out`; 29 stacks; no cdk-nag failure |
| 6 | Synthesized PM permit (`releaseView`) | Read `infra/cdk.out/Galaxy-dev-ProjectManagement.template.json` | PASS — `permit(principal == Client::"<ImportValue Galaxy-dev-ComponentIdentities:…productorderingClientId…>", action == GalaxyIdentity::Action::"readProjectReleaseView", resource) when { context.sourceComponent == "product-ordering" };` — named-Client pin intact |
| 7 | Synthesized PO IAM | Read `infra/cdk.out/Galaxy-dev-ProductOrdering.template.json` | PASS — 2 `ssm:GetParameter` statements on `arn:aws:ssm:us-east-2:…:parameter/galaxy/dev/project-management/api-endpoint` (API + consumer roles), 0 `ssm:PutParameter`; 0 references to `Galaxy-dev-ProjectManagement` |
| 8 | Source hygiene grep | `grep -rnE "eval\(|exec\(|compile\(|shell=True|subprocess\.|os\.system|pickle\.loads|yaml\.load\("` over changed Python; `grep -rnE "localStorage|dangerouslySetInnerHTML|innerHTML|new Function|eval\("` over `apps/project-portal/src`, `apps/studio/src`, `packages/api-clients/src` | PASS — only `re.compile` (router version regex, upload-policy pattern, test regexes); no dynamic code execution or shell; frontend hits are comments and absence assertions in tests only (delivered PKCE transient `sessionStorage` verifier/state remains) |
| 9 | Redacted secret scan | Python scan over 142 changed/untracked non-board, non-change-record files (assignment pattern `(api[_-]?key|secret|password|token)\s*[:=]\s*["'][^"']{8,}["']` plus `AKIA…`, PEM private key, `ghp_…`), printing path:line and key name only | PASS — 2 hits, both the deliberate test sentinels `TOKEN`/`SECRET` at `services/product-ordering/tests/test_project_client.py:49-50` (values `sentinel-m2m-token-value`/`sentinel-m2m-secret-value`, used to prove they never appear in logs/errors/payloads); no real credential |
| 10 | MCP manifest validation | `uv run python services/project-management/mcp/validate_manifest.py` + manifest inspection | PASS — `OK: 23 tools match the design table 1:1`; `authMode=callerToken`; 18 of 23 tools `requiresUserConfirmation=true`; all 23 `outputHandling=untrusted-render-only`; 23/23 closed input schemas (`additionalProperties: false`); 0 `releaseView` references |
| 11 | Full PO suite | `uv run pytest services/product-ordering/tests -q` | PASS — 919 passed |
| 12 | Full PM suite | `uv run pytest services/project-management/tests -q` | PASS — 905 passed |
| 13 | Focused SEC-5 umbrellas/child tests | `uv run pytest services/product-ordering/tests/test_umbrella_revisions.py::test_child_order_revision_naming_another_customer_is_400_naming_the_supplemented_order ::test_child_order_revision_naming_no_customer_is_400_naming_the_supplemented_order ::test_umbrella_revision_naming_no_customer_is_400_naming_the_supplemented_order ::test_date_only_umbrella_revision_naming_no_customer_is_400_naming_the_supplemented_order -q` | PASS — 4 passed |
| 14 | Focused SEC-7 auto-release audit test | `uv run pytest services/project-management/tests/test_projection_hierarchy.py::test_transactional_auto_release_audits_each_site_release_state_change -q` | PASS — 1 passed |
| 15 | PO contract tests (security behaviours) | `uv run --with schemathesis pytest tests/contract/test_product_ordering_contract.py -k "revision or child_order or umbrella or rollup_exception or closed_payload or mass_assignment" -q` | PASS — 24 passed |
| 16 | PO contract tests (revision customer rules) | `uv run --with schemathesis pytest tests/contract/test_product_ordering_contract.py -k "child_order_revision or umbrella_revision" -q` | PASS — 10 passed (6 new SEC-5/SEC-6 cases + 4 prior revision cases) |
| 17 | PM contract tests (release view + hierarchy) | `uv run --with schemathesis pytest tests/contract/test_project_management_contract.py -k "order_release_view or hierarchy or release or rollout" -q` | PASS — 21 passed |
| 18 | Integration hierarchy suite (local) | `uv run pytest tests/integration/test_project_hierarchy_dev.py -q` | PASS — 10 passed (incl. `revision_customer_guard__child_and_umbrella_rejected` and `projection__transactional_auto_release_audits_each_site`) |
| 19 | Focused integration SEC-5/SEC-7 tests | `uv run pytest tests/integration/test_project_hierarchy_dev.py::test_project_hierarchy__revision_customer_guard__child_and_umbrella_rejected ::test_project_hierarchy__projection__transactional_auto_release_audits_each_site -q` | PASS — 2 passed |
| 20 | Studio UI tests (umbrella cockpit) | `npm run test --workspace @galaxy/studio -- --run src/test/umbrellaCockpit.test.tsx` | PASS — 17 passed |
| 21 | Portal UI tests (hierarchy) | `npm run test --workspace @galaxy/project-portal -- --run src/test/hierarchy.test.tsx --no-file-parallelism` | PASS — 22 passed |
| 22 | SEC6-ORDER repro (fresh) | Ran the test-report repro with the PM client raising `ProjectManagementUnavailable` for an absent-customer changed-scope umbrella revision | Observed — `503 ProjectManagementUnavailable` (design/contract wording promises `400 InvalidReference`); see SEC-8. No view/site data in the response. |
| 23 | Implementation digest (after) | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-project-hierarchy-model` | PASS — `3af20427…d76764` (unchanged; equals before and assignment) |
| 24 | Live/deployed checks | deploy disabled (`stages.deploy: false`); no dev environment | SKIP — no deployed endpoints to probe or smoke-test |
| 25 | ADK agent evals (`adk eval`) | `agents/` and ADK runtime are not in the tree; evals marked pending model profile | SKIP — manifest + eval cases verified; no runtime to execute |
| 26 | Playwright e2e (`tests/e2e/project-hierarchy.spec.ts`) | Requires deployed portal/studio URLs + e2e credentials (not available; deployment disabled) | SKIP — flows collected but skipped by design; testids asserted in the UI unit suites above |

A mixed single-file `pytest` invocation that combined a product-ordering test
file and a project-management test file failed to collect (cross-package
conftest collision, no tests ran); each package was then run separately and
passed as listed above.

## 2. Security-loop fix verification (SEC-5, SEC-6, SEC-7)

### SEC-5 — Child-order revision cross-tenant customer guard → **verified fixed**

- **Intake guard.** `accept.py:1096-1115`: the `childRevision` branch now calls
  `validation.validate_child_revision_customer(child_order_id=original_order_id,
  child_order=original_payload, revision_order=body_dict)`
  (`accept.py:1104-1108`) **before** `_apply_child_revision_inheritance`
  (`accept.py:1109`). `original_payload` is the supplemented order's stored
  `order_payload` (local read, `accept.py:1034-1035`); the guard makes no PM
  call.
- **Rule.** `validation.py:486-521` (`_require_revision_customer_match`):
  `customer_party_ids(supplemented)` empty → fail closed 400; revision customer
  ids absent/empty → 400 naming the supplemented order; non-intersecting → 400
  naming both customers. `validate_child_revision_customer`
  (`validation.py:524-545`) applies it to the child order with
  `supplemented_label="child order"`. The message names the supplemented child
  order id and the customer ids, never a site or project id.
- **No write / no event on rejection.** The guard runs in step 4b before any
  catalog/agreement read or write; unit tests assert order-row count, publisher
  envelopes, `_revision_rows` and both orders' `acknowledged` state unchanged;
  same-key resubmission returns the original 400
  (`test_umbrella_revisions.py` child-revision tests; integration replay
  assertion).
- **Both entries.** The sync REST handler and the async SQS consumer share
  `_accept_core`; `test_async_entry_applies_the_umbrella_revision_path_rule` /
  `test_async_entry_rejects_a_foreign_project_reference_on_an_umbrella_revision`
  and the integration async record (permanent ack, nothing stored, no event,
  deterministic redelivery) passed.
- **Defence in depth (optional guidance item 2) not added.** The PM order-feed
  projection still joins the child/child-revision project by the event's
  `projectReference` without re-checking the project customer
  (`projection.py:744-756`). The primary guard at intake covers every entry,
  the child's project was already validated to belong to the child's customer
  at child intake (`validation.validate_child_project`,
  `validation.py:840-869`), and the projection input is the trusted internal
  order read-back (M2M). Recorded as a residual note, not a finding.
- **Tests (fresh).** Focused 4 passed; full PO 919 passed; contract
  `same_customer_201` / `cross_customer_400_invalid_reference` /
  `absent_customer_400_invalid_reference` passed; integration sync+async passed.

### SEC-6 — Unconditional present-and-intersect revision customer rule → **verified fixed** (one wording/ordering residual, SEC-8)

- **Design.** `design.md` now states the rule unconditionally for both revision
  kinds (lines ~840-850, 925-930, 960-967, 1246-1252, 1341, 1425): a revision
  MUST carry its customer party ids and they MUST intersect the supplemented
  order's; absent/empty or non-intersecting → `400 InvalidReference` naming the
  supplemented order; “the check is never conditional on the revision naming a
  customer”; claimed to run before any PM release-view read or changed-scope
  gate.
- **Contract.** `contracts/openapi/product-ordering.yaml` (lines 104-108,
  430-437, 2611-2617, 3408-3412, plus the new BadRequest `InvalidReference`
  example at ~2795) states the same rule for umbrella and child-order
  revisions and the ordering claim.
- **Implementation.** `validate_umbrella_revision_customer`
  (`validation.py:548-569`) and `validate_umbrella_revision_linkage`
  (`validation.py:785-837`, guard at 813-820) require presence **and**
  intersection; the old `if revision_customers and …` conditional is gone. The
  date-only path (`accept.py:507-516`) applies the guard before any PM read —
  unit and integration tests assert `pm_client.calls == []`. Child-order
  revisions use the same helper (`validation.py:524-545`).
- **Changed-scope umbrella ordering.** `accept.py:517` performs the
  order-scoped PM read before the guard at `accept.py:520` → **SEC-8**
  (advisory, below). The guard is still evaluated unconditionally whenever the
  read succeeds; the 409 site gate (`accept.py:527-528`) is never reached for a
  rejected revision.

### SEC-7 — Order-feed auto-release site release-state audit → **verified fixed**

- `projection.py:416-547` (`_auto_release_sites`): for each pending
  (not-already-released, not-in-a-release) site, in the same `conn`
  transaction, it inserts the release membership, updates the site release
  state and calls `audit.write_site_release_state_change(conn, site_id=…,
  previous_state=…, new_state=_RELEASED, actor=actor,
  correlation_id=correlation_id)` (`projection.py:499-507`).
- Audit content (`audit.py:115-147`): `entity_type="projectSite"`,
  `action="stateChange"`, `old_values={"releaseState": previous}`,
  `new_values={"releaseState": new}`, `context={field, oldValue, newValue}` —
  no secrets, no PII. Actor is `audit.system_actor()`
  (component `project-management`, type `system` — never anonymous), correlation
  id is the consumer's.
- Idempotency: sites already `released` or in a release are skipped before the
  audit write (`projection.py:459-468`), so a redelivered event writes no
  entry. Unit test asserts exactly 2 entries for 2 sites with actor/correlation/
  old-new values and no new entry on redelivery; integration test passed.

## 3. Findings

### SEC-8 (test report: SEC6-ORDER) — Umbrella-revision customer guard runs after the order-scoped PM read (minor, advisory)

- **Severity:** minor (advisory). Not a blocker or major: no auth bypass, no
  cross-tenant acceptance, no site/project data disclosed, fail-closed on PM
  outage, and a bounded single read per rejected request.
- **Location:** `services/product-ordering/src/product_ordering/accept.py:480-529`
  (`_check_umbrella_revision_path`: `read_order_project_release_view` at
  `:517` precedes `validate_umbrella_revision_linkage` at `:520`, whose first
  step is `_require_revision_customer_match`, `validation.py:813-820`). The
  guard gap applies to changed-scope umbrella revisions **and** to umbrella
  revisions that supply a `projectReference` without a scope change (both take
  the read-first branch); the date-only branch (`:507-516`) checks first.
- **Explanation:** the amended design/contract wording (SEC-6) says the revision
  customer rule is “checked at revision intake before any project-management
  release-view read or changed-scope gate”. For changed-scope / supplied-project
  umbrella revisions the implementation makes the order-scoped PM read first:
  - fresh repro (PM client raising `ProjectManagementUnavailable`): an
    absent-customer changed-scope umbrella revision returns
    **`503 ProjectManagementUnavailable`** instead of `400 InvalidReference`
    (no data in the body; nothing stored);
  - with PM reachable the unit test
    `test_umbrella_revision_naming_no_customer_is_400_naming_the_supplemented_order`
    passes while recording `pm_client.calls == 1` (`kind="order"`), then
    `400 InvalidReference`;
  - no site code or release state is disclosed (integration test asserts
    `"site-a"` and `"released"` absent from the 400 message; the 409 site gate
    is never reached after a guard failure);
  - the read is scoped to the supplemented umbrella order id only (caller
    cannot select a project) and the intake caller is a trusted M2M client
    (`manageProductOrder` Cedar permit pins the CPQ simulator client; the
    orchestration M2M client holds the same action for the report path). The
    400-vs-503 distinction is an order-existence/linkage oracle for those
    M2M clients only — the same class as SEC-4.
- **Fix guidance:** call `validation.validate_umbrella_revision_customer` before
  `read_order_project_release_view` for all umbrella revisions (mirroring the
  date-only branch, then let the linkage check keep the project-reference /
  project-customer checks after the read); or relax the wording in
  `design.md` and the contract (`technical-designer`) to say the guard is
  evaluated on the successful read path. Add a unit case asserting
  `pm_client.calls == []` for the rejected changed-scope revision.
- **Owner:** `backend-developer` (implementation; coordinate wording with
  `technical-designer` if the wording route is chosen).

### SEC-1 (carried) — Optional `productOrderingM2mClientId` falls back to a broader `releaseView` permit (minor, advisory)

- **Severity:** minor (advisory).
- **Location:** `infra/lib/project-management-stack.ts:183` (optional prop) and
  `:367-372` (fallback `permit(principal, action == …"readProjectReleaseView",
  resource) when { principal is Client && context.sourceComponent ==
  "product-ordering" }`).
- **Status:** unchanged in this round. The wired deployment
  (`infra/bin/galaxy.ts` passes `productOrderingM2mClientId`) and the
  synthesized PM template pin the named product-ordering Client (verified in
  check 6), so there is no live impact. Risk: a mis-wired instantiation widens
  the internal read to any accepted M2M Client with `sourceComponent =
  product-ordering`.
- **Fix guidance:** make the prop required or emit no permit / a `forbid` when
  absent; keep the stack test asserting the named-Client pin.
- **Owner:** `devops-engineer`.

### SEC-2 (carried) — Pre-existing `pillow 13.0.0` moderate advisory (`CVE-2026-137940`) (minor, advisory)

- **Severity:** minor (advisory; moderate CVSS 5.7; not high/critical).
- **Location:** `uv.lock:1973` (transitive via `fpdf2`, used by
  `services/project-management/src/project_management/pdf.py`).
- **Status:** unchanged; `uvx pip-audit` reports the same single moderate
  finding across 55 prod deps; `uv.lock` unchanged vs base; `pdf.py` does not
  parse images or Pillow objects from untrusted input. No high or critical
  finding.
- **Fix guidance:** track in the dependency baseline; upgrade once a fixed
  release exists and re-run `pip-audit`.
- **Owner:** `devops-engineer`.

### SEC-3 (carried) — `ProjectClient` SSM endpoint validation accepts plain `http` and any host (minor, advisory)

- **Severity:** minor (advisory; defence-in-depth).
- **Location:** `services/product-ordering/src/product_ordering/project_client.py:245`
  (`parts.scheme not in ("https", "http")`).
- **Status:** unchanged. The value is infrastructure-written (IAM-scoped
  parameter, never request/event-derived), so the SSRF property holds;
  accepting `http` and any hostname is looser than needed.
- **Fix guidance:** require `https` and optionally an
  `execute-api.<region>.amazonaws.com` host allowlist; map anything else to
  `503 ProjectManagementUnavailable`; add a unit test.
- **Owner:** `backend-developer`.

### SEC-4 (carried) — UUID existence oracle before authorization in hierarchy item handlers (minor, advisory)

- **Severity:** minor (advisory; parity with delivered PM baseline).
- **Location:** `services/project-management/src/project_management/hierarchy.py`
  (`_load_group` ~725-733, `get_rollout_group`, `_load_release`,
  `create_rollout_group`, `create_release`).
- **Status:** unchanged; both `releaseView` reads (project- and order-scoped)
  deliberately authorize before existence, so they are not oracles. The item
  handlers still return 404/400 for unknown ids before the per-item Cedar
  decision.
- **Fix guidance:** optional hardening (authorize first or uniform response) or
  document the accepted low-risk parity.
- **Owner:** `backend-developer`.

## 4. Access, authentication and authorization

- **Every route authenticated.** All new PM routes (rolloutGroup, release,
  project- and order-scoped releaseView) are wired through
  `tmf_handler(..., auth=auth_config())` (Cognito JWT authorizer at API Gateway
  + handler-level auth required by default). No route, authConfig, parameter or
  secret was added or changed in the cycle-3 fix round.
- **Order-scoped release view.** `get_order_project_release_view_handler` uses
  the same Cedar decision (`action=readProjectReleaseView`,
  `resource=ProjectReleaseView`, `extra_context={"sourceComponent":
  "product-ordering"}`) **before** any existence lookup (verified in cycle 2 and
  unchanged); the synthesized permit pins the named product-ordering Client
  (check 6). Contract `denied_403_no_site_data` and unit
  `release_view__order_scoped_*` passed in this run’s contract suite (21 PM
  contract tests).
- **Customer-scoped commands and reads (fail closed).** New PM commands call
  `_authorize_manage`/`_authorize_release` before writes; Cedar permits for
  `manageRolloutGroup`/`manageRelease` require
  `principal is User && roles.contains("customerProjectManager") &&
  context.assignedCustomers.contains(context.targetCustomer)`; reads reuse the
  delivered `readProjectData` scoping and PM row filter; policy outage → 503
  fail closed. Full PM suite 905 passed.
- **Intake authorization.** Product-order commands are gated by
  `orders.authorize_command()` → Cedar `manageProductOrder`; the synthesized PO
  template permits only the named CPQ simulator client (and the orchestration
  M2M client for the report path). The async entry is authorized by the queue
  policy boundary and shares `_accept_core` (so the SEC-5/SEC-6 guard applies
  identically, verified by the async contract/integration tests).
- **Least-privilege infra.** PO stack: 2 read-only `ssm:GetParameter` grants on
  the exact parameter ARN, 0 write grants, no PO → PM stack reference; PM stack
  is the sole writer of the SSM parameter and the Cedar permit; no new secret,
  queue, table, bucket, scheduler or hourly-charged service; `cdk-nag` clean
  (check 5-7).

## 5. Input handling and SQL safety

- **Closed payloads / mass assignment.** `ProductOrderCreate`/`ProductOrderUpdate`
  are `extra="forbid"`; server-assigned `orderClassification`/`state`/… are
  outside the allowlists and rejected 400 naming the key. `RolloutGroupCreate/
  Patch/Manager/SiteCommand` and `ReleaseCreate/SiteCommand` are closed
  (`extra="forbid"`, contract `additionalProperties: false`); `releaseState`/
  `changePath`/`rolloutGroupId`/`releaseId` are read-only/derived. Contract
  `closed_payload_mass_assignment` tests passed (24 PO contract tests).
- **SQL.** All new/amended queries use `%s`-bound parameters; dynamic `WHERE`
  fragments are built only from literal predicates with bound parameters
  (`hierarchy.py:408-545`, `reads.py:491-542`); `= ANY(%s)` passes parameter
  lists; table/column names are module constants. No f-string or concatenation
  of user values into SQL. The cycle-3 changes add no SQL.
- **No dynamic code execution.** No `eval`/`exec`/`compile` on untrusted input,
  no shell/subprocess, no template/expression evaluation (JSONata untouched).
  Grep clean (check 8).
- **ProjectClient boundary (unchanged).** Project/order ids canonicalised as
  UUIDs and percent-encoded (`quote(canonical, safe='')`); non-UUID project id
  is `400 InvalidReference` before any request; non-UUID order id fails closed
  `503` without a request. Responses Pydantic-validated (bounded model,
  response size cap 1 MiB, connect 2 s / read 3 s, no redirects, no retries); a
  project-scoped reply echoing a different project id is a 503. Errors log only
  an exception type, a status class or a fixed message — never upstream bodies,
  headers, tokens or secrets (`test_project_client.py` in the 919-passed run).
- **Reference validation.** Child intake: parent exists/umbrella/not-child-or-
  revision, parent customer intersects child customer (TM-01), roll-up not
  final, agreement is the parent's, project active and belongs to the child's
  customer, every place is a released site of the project. Child-order
  revision: unconditional present-and-intersect customer guard (SEC-5, fixed) +
  inherited-reference mismatch rejection. Umbrella revision: unconditional
  present-and-intersect customer guard (SEC-6, fixed), order-scoped linkage,
  supplied `projectReference` consistency check only, release-state gate over
  changed scopes (SEC-8 ordering, advisory).

## 6. Secrets, SSM configuration and logs

- No new secret; the product-ordering M2M token is reused from Secrets Manager
  through the delivered provider (`project_client.py:481-485`); no token in
  code, env files, logs, events, step results or the repo. Redacted secret scan
  clean (2 deliberate test sentinels, check 9).
- SSM base URL is infrastructure-written by the PM stack, read-only grant,
  validated (`_endpoint_from_parameter`: absolute http(s), hostname required,
  no credentials/query/fragment, only the contract base path, else 503 fail
  closed).
- The cycle-3 changes add no endpoint, parameter, env var, secret, IAM grant or
  route (confirmed in code and templates; no infra file changed).

## 7. Frontend (Project Portal + Galaxy Studio)

No frontend file changed in the cycle-3 fix round; re-verified the changed
frontend in this run:

- No tokens in persistent storage: the changed Studio screen and Portal
  hierarchy components use the in-memory access token; in-memory JWT for the
  AppSync `connection_init`; no `localStorage` in production code; test
  assertions confirm empty storage after render. Only delivered PKCE transient
  `sessionStorage` remains.
- No unsafe HTML: no `dangerouslySetInnerHTML`/`innerHTML`/`eval`/
  `new Function` in changed frontend (check 8); CPQ-supplied strings render as
  React text nodes; hostile string tests passed.
- UI suites re-run: Studio `umbrellaCockpit` 17 passed, Portal `hierarchy` 22
  passed.

## 8. Agents and MCP tools

- No new agent, no model profile change (`agents/` runtime not in tree).
- Manifest re-verified (check 10): 23 tools, `authMode: callerToken`, 18
  side-effecting tools all `requiresUserConfirmation: true`, all
  `outputHandling: untrusted-render-only`, 23/23 input schemas closed, no
  `releaseView` tool; `validate_manifest.py` OK. ADK eval execution SKIP (no
  runtime/model profile), documented.

## 9. Threat-model re-verification (mitigations + carry-forwards)

| Required mitigation (threat model) | Verified in amended design + implementation? |
|---|---|
| AuthN on every entry point (new PM commands, both releaseView reads, async command channel, PO intake sync+async) | **Yes** — `tmf_handler(auth=auth_config())` on every route; queue send restricted; M2M token from Secrets Manager; unchanged by the fix round |
| Customer-scoped AuthZ, fail-closed 503, Cedar actions (`manageRolloutGroup`, `manageRelease`, `readProjectReleaseView`) | **Yes** — synthesized permits; PM full suite 905 passed; named-Client pinned releaseView permit (check 6) |
| Child-order reference validation incl. parent-customer check (TM-01), released-site gate, umbrella-revision path, classification stamping | **Yes** — passed tests on both entries; cross-tenant parent integration test |
| **Cross-tenant revision customer guard — child-order revisions (SEC-5)** | **Yes — fixed** — `accept.py:1104` + `validation.py:524-545`; present + intersect; 400 naming the supplemented child; nothing stored/no event; sync + async; unit/contract/integration tests passed |
| **Cross-tenant revision customer guard — umbrella revisions (SEC-6)** | **Yes — fixed** — unconditional present + intersect (`validation.py:486-521`, `:813-820`), date-only guard before any read (`accept.py:507-516`), wording in design/contract; ordering residual SEC-8 (advisory) |
| Closed payloads; server-assigned `orderClassification`; `state` not patchable; `releaseState` only via release command | **Yes** — closed models + closed contract; contract tests passed |
| Internal-only roll-up exceptions not command-reachable (T2) | **Yes** — `ALLOWED_TRANSITIONS` excludes both; domain + contract tests |
| Atomic release + 409 guards + `UNIQUE(site_id)` + CHECK enums (T3) | **Yes** — one DSQL transaction, guards tested |
| Backfill fabricates no events/audit and is re-runnable (T4) | **Yes** — DML-only `UPDATE … WHERE release_state IS NULL`; migration test (unchanged by the fix round) |
| Repudiation audit trail with actor/correlation (R1); backfill intentionally no audit (R2) | **Yes — SEC-7 fixed** — auto-release writes one `projectSite`/`stateChange` audit entry per auto-released site in the same transaction (system actor, correlation id, old/new `releaseState`), redelivery no-op (unit + integration) |
| IDOR / tenant isolation (I1) | **Yes — SEC-5 fixed** — Cedar customer-scoped commands/reads; PM row filter; own-PM validation; M2M-only authorize-before-existence reads; revision customer guard now on every revision path at intake |
| Secrets not in logs/events/step results/repo (I2) | **Yes** — no new secret; redacted scan clean; no durable functions; client logs type only; audit values are state names only |
| `releaseView` denied to user tokens / other components (I3) | **Yes** — named-Client permit + `sourceComponent`; unit + integration + contract + synth verified for both project- and order-scoped reads |
| Fail-closed 503 on PM outage / unlinked order, nothing stored, idempotent retry (D1) | **Yes** — order-scoped 404 → 503; outage + same-key retry tests passed; note SEC-8: a mis-scoped changed-scope umbrella revision also returns 503 under PM outage (fail closed, no data) |
| OCC retry / bounded volumes (D2/D3) | **Yes** — existing transaction wrapper; bounded response; batched reads; auto-release adds one audit row per site in the same transaction |
| Own-PM privilege validation (E1) | **Yes** — active PM + assigned customer; tests passed |
| Agent tool overreach (E2) | **Yes** — manifest/validator verified; confirmation gating; caller-token auth; no new agent |
| Cross-tenant parent/revision reference (E4 / TM-01) | **Yes — fixed for child orders, umbrella revisions and child-order revisions** (absent/empty or non-intersecting → 400; SEC-8 ordering advisory only) |
| SSRF via outbound call | **Yes** — fixed stack-configured base URL from SSM written by the PM stack; id canonicalised/encoded; no redirects; value validated; no user-influenced URL |
| Callback spoofing/replay | **Yes (N/A)** — no callback/webhook/polling/durable function added |
| Mass assignment in TMF PATCH | **Yes** — closed allowlists; server-assigned fields read-only |
| DLQ replay safety (idempotency) | **Yes** — principal-scoped `Idempotency-Key`; eventId dedupe; rejected commands publish nothing; permanent-ack vs transient-redeliver; auto-release redelivery no-op |
| Async command entry coverage for new PM commands (TM-02) | **Yes** — `_COMMAND_HANDLERS` registration, closed bodies, same Cedar decision, dual-entry tests passed |

### Threat-model code-review carry-forwards (all six re-verified)

| # | Carry-forward | Verification | Result |
|---|---|---|---|
| 1 | Command-driven transitions to `acknowledged → failed` and `inProgress → cancelled` still 409 | `ALLOWED_TRANSITIONS` excludes both; `validate_transition` guards command paths; contract `rollup_exception` test passed (24-test contract run) | PASS |
| 2 | `orderClassification` rejected on create/patch | Closed models + closed contract allowlists; contract `closed_payload` / mass-assignment tests passed | PASS |
| 3 | No tokens in `localStorage`; no `dangerouslySetInnerHTML` of CPQ strings | `grep` clean; UI suites 17 + 22 passed; test assertions on empty storage and absence of unsafe HTML | PASS |
| 4 | New MCP tools inside the delivered permission model with confirmation gating | Manifest inspection + `validate_manifest.py` OK; manifest summary (check 10) | PASS |
| 5 | Backfill migration test asserts no outbox rows/audit entries and is re-runnable | `test_backfill_sets_pre_existing_sites_released_without_events_or_audit` in the 905-passed PM suite; SQL DML-only; service/infra copies identical | PASS |
| 6 | `releaseView` denied for user tokens (Cedar `sourceComponent` binding) | Synthesized permit pins the named Client (check 6); unit + integration `release_view__user_token_denied_m2m_allowed` + contract `denied_403_no_site_data` in the 21 passed PM contract tests | PASS |

## 10. Residual risk notes (non-blocking)

- The order-feed projection trusts the order service's validated references
  (child project join without a customer re-check at `projection.py:744-756`).
  Intake is the authoritative guard on every entry; recorded as accepted
  defence-in-depth depth.
- Revision guard 400 messages name the supplemented order id and its customer
  party id (reference ids, not PII) to the trusted M2M intake caller — the
  contract-required message shape; same class as SEC-4’s existence oracle.
- Changed-scope umbrella revision guard ordering (SEC-8) leaves a 400-vs-503
  distinction for the CPQ/orchestration M2M clients and one order-scoped PM
  read per rejected changed-scope umbrella revision.
- With PM reachable and the supplemented order unlinked, a revised umbrella is
  `503` (order-scoped 404 → 503); no fallback to a stored or child project
  (verified in cycle 2 and unchanged).

## 11. Conclusion

Verdict: **PASS**.

The cycle-2 major SEC-5 is verified fixed at child-revision intake on both the
sync REST and async SQS entries: the revision's customer party ids must be
present and intersect the supplemented child order's, absent/empty or
non-intersecting ids are `400 InvalidReference` naming the supplemented child
order, nothing is stored and no event is published, and the same-key replay
returns the original rejection. SEC-6 is verified fixed in design, contract and
code (unconditional present-and-intersect rule for umbrella and child-order
revisions, date-only path checked before any PM read). SEC-7 is verified fixed:
the order-feed auto-release writes one `projectSite` `stateChange` audit entry
per auto-released site in the same transaction with system actor and
correlation id, and a redelivered event writes none.

The amended design/contract claim that the revision customer guard runs before
any PM release-view read is not literally true for changed-scope (or
supplied-project) umbrella revisions — recorded as advisory SEC-8 with owner
`backend-developer`. No site code or release state is disclosed, the guard is
still enforced whenever the read succeeds, nothing is written on rejection, and
PM outage fails closed (503). The carried advisories SEC-1..SEC-4 remain as
before (deployed infra pins the named Client; no high/critical dependency;
endpoint parameter infra-written; item-handler oracle parity). No blocker or
major finding remains.

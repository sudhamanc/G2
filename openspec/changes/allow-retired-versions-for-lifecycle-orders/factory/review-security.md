# Security review — allow-retired-versions-for-lifecycle-orders (#28)

- **Mode:** code (post-test). Reviewer: `security-reviewer`. Date: 2026-12-16.
- **Scope:** build commit `6e352eba` + test commit `8deb5b0d` (retired-versions diff only; parallel-wave edits to product-catalog/product-ordering from entity-audit-trail / installed-base excluded).
- **Inputs:** `factory/threat-model.md`, `factory/test-report.md`, `design.md`, spec deltas, board m-1577/m-1578/m-1669/m-1670 (R-1 acceptance + #11 mitigation), m-1793 (test-stage review-request).
- **Baseline:** AGENTS.md §8.6 (security), §8.2 (idempotency), §8.4 (DSQL).

## 1. Verdict

**PASS.** Every threat-model mitigation the design committed to is implemented in
the code at the cited locations (§2, §5). The six review-focus questions
(§3) surface **no new security defect** beyond the already-accepted R-1 residual.
There are **no blocker, major or minor findings**. R-1 is not re-raised (accepted
residual, board m-1578/m-1670); its #11 mitigation is verified in place (§3.1).

This change is the FIRST-ARCHIVE candidate and is clear to archive from a security
standpoint.

## 2. Threat-model mitigation verification (per control, file:line)

Each row walks `factory/threat-model.md` and confirms the control exists in code
(not just specified). "Implemented" = the control is present and reachable.

| TM | Control required by design | Implemented? | Evidence (file:line) |
|---|---|---|---|
| TM-2 | Closed typed `action` enum at the boundary so unknown values never reach the predicate | **Yes** | `ItemCreate.action: Literal["add","modify","delete","noChange"]` (`accept.py:133`); `ProductOrderCreate.model_validate` + `ValidationError → TMF 400` (`accept.py:224-225`); contract closed enum `ItemAction: [add, modify, delete, noChange]` (`contracts/openapi/product-ordering.yaml:3108-3111`); predicate set `_RETIRED_LIFECYCLE_ACTIONS = frozenset({"modify","delete"})` (`domain.py:380`) — `noChange` correctly excluded |
| TM-4 | Persist the retired-version claim (item `action`, version ref) + usage seam; log rejections | **Yes** | `product_order_item.action` persisted via parameterized INSERT (`repository.py:111-115`, `accept.py:439`); one `product_spec_usage` row per distinct referenced version (`accept.py:480-488`; `repository.py:185-189`, `insert_spec_usage` `repository.py:563+`); rejections logged `outcome=rejected-permanent` (`consumer.py:150-163`) |
| TM-5 | 400 message limited to caller's own input + state (item label, version id, state, reason, caller's action); no spec name/family/characteristics/version-number/secret | **Yes** | Retired-new-sales message built from fixed strings + caller-supplied ids only (`domain.py:412-421`); draft/test message byte-identical and preserved (`domain.py:422-431`); contract example `retiredNewSalesVersion` (`product-ordering.yaml:2324-2329`) pinned byte-for-byte by `test_product_ordering_contract.py:637` |
| TM-6 | No secrets/PII in logs, events or error bodies; redaction unchanged | **Yes** | Consumer logs only the fixed `reason` enum + bounded `external_id`/`correlation_id` as structured JSON fields — attacker-controlled message text is never logged (`consumer.py:150-160`); `X-Correlation-Id` bounded at 128 chars (TM-03, `router.py:31-35,59-60`); no new event type; `git grep` over the diff finds no hard-coded secret |
| TM-7 | No new I/O; rejection cheap; unchanged catalog-unavailable posture | **Yes** | Rule consumes the catalog read the pipeline already performs (`catalog.get_version`, `accept.py:300`); `validate_item_version` is pure (no I/O); rejection raises before the acceptance transaction (step-5 loop `accept.py:293-334` precedes the step-7 write transaction `accept.py:402+`) |
| TM-8 | No IAM/policy/audience/Cedar change; rule enforces exactly the decided matrix | **Yes** | Diff touches no `infra/`, no Cedar policy, no audience; same authN (Cognito M2M JWT / IAM-only SQS) + fail-closed Cedar `manageProductOrder`; the only widening is the decided retired×{modify,delete} acceptance |
| TM-3 / R-2 | Bounded acceptance window for post-retirement cache staleness (accepted by design) | **Yes (accepted)** | Rule keys on the version's current `lifecycle_status` at validation time; no transition-history check (test-report m-1539 note: a rollback re-activated version passes as `active`, consistent with the delivered posture). Bounded by the catalog client TTL; accepted by HLD D4/Risks — no code owed |
| TM-9 / R-1 | (Action-trust) — accepted residual, not an in-scope control | **Accepted residual** | See §3.1. Not re-raised; #11 mitigation verified in place |
| DLQ / idempotency | New 400 ∈ permanent statuses: logged + acked, never redelivered, DLQ untouched; failed command does not consume its idempotency key; re-validation deterministic | **Yes** | `PERMANENT_STATUSES = frozenset({400,401,403,404,409})` (`domain.py:573`); `is_permanent` (`domain.py:578`); permanent → log + `continue` (ack), no redelivery (`consumer.py:149-163`); deterministic re-submission returns the same 400 with no order (test PO-12, `test_consumer.py`) |
| All-or-nothing | Validate every item before any write; first offender raises; zero rows result | **Yes** | Step-5 loop validates all items before the step-7 transaction (`accept.py:293-334` vs `accept.py:402+`); pinned by PO-8 (`test_accept.py::test_one_offending_item_rejects_the_whole_order_no_partial_order`) |
| Single gate | `validate_item_version` is the only version-state check; one production call site | **Yes** | Only production caller is `accept.py:314` (grep across `services/`); sync router, SQS consumer and revision creates all run the shared `accept_product_order` — the rule cannot be bypassed by channel |

## 3. Review-focus analysis

### 3.1 Action-aware acceptance — bypass analysis (R-1 residual, not re-raised)

**Can a sender declare `action=disconnect`/`change` to bypass the new-sales
refusal, or vice-versa?** No.

- `disconnect` and `change` are **not** members of the closed enum. They are
  rejected with a TMF 400 at the Pydantic boundary (`accept.py:133` Literal,
  `accept.py:224-225` ValidationError→400) **before** `validate_item_version`
  runs. They can never reach the predicate.
- `noChange` + retired → **rejected** (`noChange ∉ _RETIRED_LIFECYCLE_ACTIONS`,
  `domain.py:380,408`). Pinned by PO-7.
- `add` + retired → **rejected** with the pinned message. No reverse bypass.
- The predicate set is exactly `{modify, delete}` — no over-permissive member.

The **only** mechanical bypass is R-1: a `manageProductOrder` holder labelling a
genuinely new-sale item `modify`/`delete` to cite a retired version. This is the
**accepted residual** (board m-1578 factory decision; m-1670 amendment). It is
**not re-raised** per the handoff.

**#11 mitigation verified in place** (the handoff's instruction): the
`add-installed-base-read-and-adopt` change gates lifecycle intake — every
`modify`/`delete` item (sync, async **and** revision, via the shared `_accept`
core) must carry an `installedBaseReference` that resolves live to an existing
active entry, else whole-order 400. The sender-declared `action` is no longer the
sole trust anchor, and every accepted reference is persisted on the order item +
create event (detectability improved). Verified against #11's threat model §5.2
(board m-1669). The remaining residual (reference is sender-declared/unbound —
no entry↔order-customer, entry↔item-product or revision-item consistency) is
routed to change 12 `add-lifecycle-action-set` (m-1670), and #11 is a hard
precondition before any live external CPQ onboarding path (m-1578). The interim
post-hoc detectability for #28 alone (usage rows + stored `action` +
`rejected-permanent` log) is confirmed present (§2 TM-4).

### 3.2 PC-1: retired-version read, auth-only, no Cedar call

**Intended, threat-model-approved posture — not a gap.**

- The delivered design pins reads as **auth-only, no Cedar call**
  (`specifications.py:345-347` "Read handlers (design §4.2 — auth-only, no Cedar
  call)"; `get_specification` `specifications.py:389-395` performs no
  `_authorize`). Mutations authorize (`specifications.py:322-330`); reads do not.
- Authentication is still enforced: every per-route `tmf_handler` is
  required-by-default authenticated (TM-02, `router.py:37-40`), so "auth-only"
  means *authenticated*, never anonymous.
- This is the **delivered catalog posture for every state**, not a widening
  introduced by #28: "the catalog is global" (`product-catalog.yaml:56,93`). The
  threat model already ruled this "not a delta … noted as an observation, not a
  finding" (§7 item 3).
- **No content leak beyond what is already scoped:** the retired read returns the
  same full stored content any authenticated caller can already read in any state;
  `retired` is terminal/immutable (PC-1 test pins immutability + no re-activation,
  `test_pc1_retired_version_readable.py`). The only state-specific field is
  `lifecycleStatus: retired`, which order intake needs and which discloses nothing
  the caller could not read via the auth-only catalog read.
- The PC-1 pinning regression (`test_pc1_retired_version_readable.py`) locks this
  posture: a different authenticated principal reads the retired version
  auth-only → 200, full content unchanged, `lifecycleStatus retired`, **no Cedar
  call** (asserted at line 164).

If retired-version reads should ever be role-scoped, that is a product-catalog
authorization decision outside #28 (threat model §7.3) — an observation, not a
finding.

### 3.3 Async permanent-rejection path (injection, retry, log-injection)

**Clean — no finding.**

- **Injection:** no SQL on this path; the 400 message is built from fixed strings
  + the caller's own ids (`domain.py:412-421`) and JSON-serialized into the
  response. No `eval`/`exec`, no dynamic templating reachable from the rejection.
- **Unbounded retry:** a permanent 400 is logged + **acked** (`consumer.py:163
  continue`), never redelivered, DLQ untouched (`domain.py:573,578`). A failed
  command does not consume its idempotency key, and re-validation is
  deterministic, so re-submission returns the same rejection with no order
  (PO-12). No retry loop.
- **Log-injection:** the `rejected-permanent` log is a structured JSON record
  (Powertools `extra`) carrying only the fixed `reason` enum
  (`consumer.py:158`), `external_id`, `correlation_id` and `attempt` as discrete
  fields — the attacker-controlled message text is **not** interpolated into the
  log message. `X-Correlation-Id` is bounded at 128 chars (TM-03,
  `router.py:59-60`), so a caller cannot bloat the log line. The dev e2e asserts
  exactly this log (`test_retired_versions_dev.py` PO-12 async leg).

### 3.4 DSQL safety (parameterized SQL, no secrets/PII in step results/logs)

**Clean — no finding.**

- **Parameterized SQL only:** every statement on the changed path uses `%s`
  placeholders — `_INSERT_ITEM` (`repository.py:111-115`, incl. the `action`
  column), `_INSERT_SPEC_USAGE` (`repository.py:185-189`), `insert_revision`,
  `insert_item_relationship`. No f-string/concatenated SQL in the diff.
- **No secrets/PII in step results, logs or events:** this change touches no
  durable-execution surface (test-report: "no agent, MCP tool, UI screen or
  durable workflow"). The usage seam carries seam columns only
  (`consumer_component='product-ordering'` + order id, `repository.py:563+`); the
  `action` column carries only closed-enum values. No secret is read, written,
  logged or echoed by the rule (threat model §1).
- **OCC/transaction shape** unchanged (acceptance runs in one transaction,
  `accept.py:405+`); no new DSQL access pattern.

### 3.5 CPQ simulator seed/router (secrets, SSRF surface)

**Clean — no finding.**

- **No secret leakage:** seeds are deterministic public UUIDv5 ids and fixed demo
  data (`customer-a`/"Acme Enterprises", `ba-acme`, `site-a`,
  `LIFECYCLE_DEMO_PRODUCT_SPEC_ID = ee2ff0aa-…`, `seed.py`). No credential, token
  or key. `git grep` over the diff finds none.
- **No new SSRF-reachable surface:** the five `retired-*` templates are **data**
  (fixed `productOrder` payloads with `{{externalId}}`/`{{relatedOrderId}}`
  placeholders, `seed.py:_lifecycle_order`) — they introduce no URL, endpoint or
  outbound call. The simulator's target URL is pre-existing configuration.
- **Closed scenario set:** `SEVEN_SCENARIOS` → `SCENARIO_SCRIPTS` is an internal
  rename (`domain.py`, `router.py:53-56,441-445`); scenario names are validated
  against the closed set at every entry point (`validate_scenario_name`,
  `router.py:571,670,1454`; `domain.py`). The contract carries the closed
  twelve-name enum in all six places (`cpq.yaml:1627,1706,1821` + descriptor),
  pinned by `test_cpq_simulator_contract.py` (twelve accepted, thirteenth
  rejected).
- The five new scripts are deterministic (`injection_latency_ms=0`,
  `injection_failure_rate=0`) — no new failure/injection behaviour.

## 4. Findings

**None.** No blocker, major or minor security defect was found in the
retired-versions diff. R-1 is an accepted residual (not re-raised, §3.1).

*Observation (no owner, no action required):* `validate_item_version`'s `action`
parameter is typed `str` rather than a closed `Literal` (`domain.py:383-390`).
This is **not** a defect — the closed validation lives at the boundary by design
(TM-2), the parameter is a required keyword-only arg (a future call site cannot
omit it), and there is exactly one production caller. Typing it as a `Literal`
would be optional defence-in-depth, not a fix.

## 5. Threat-model mitigations verified (summary)

| Control | Verified in code |
|---|---|
| TM-2 closed enum at boundary | ✅ `accept.py:133,224-225`; `domain.py:380`; `product-ordering.yaml:3108-3111` |
| TM-4 usage rows + stored action + rejection log | ✅ `accept.py:439,480-488`; `repository.py:111-115,185-189`; `consumer.py:150-163` |
| TM-5 pinned 400 message content | ✅ `domain.py:412-431`; `product-ordering.yaml:2324-2329`; contract test `:637` |
| TM-6 no secrets/PII in logs/events | ✅ `consumer.py:150-160`; `router.py:59-60`; git-grep clean |
| TM-7 no new I/O / cheap rejection | ✅ `accept.py:300,293-334,402+` |
| TM-8 no IAM/Cedar/audience delta | ✅ diff touches no `infra/`/policy |
| TM-3/R-2 cache-staleness window | ✅ accepted by design (HLD D4), TTL-bounded |
| DLQ / idempotency (permanent 400) | ✅ `domain.py:573,578`; `consumer.py:149-163`; PO-12 |
| All-or-nothing mixed orders | ✅ `accept.py:293-334` vs `402+`; PO-8 |
| Single gate / shared handler | ✅ sole caller `accept.py:314`; sync+async+revision share `accept_product_order` |
| R-1 (#11 mitigation in place) | ✅ verified via #11 threat model §5.2 (m-1669); residual → change 12 (m-1670) |

**Verdict: PASS — first-archive candidate, clear to archive.**
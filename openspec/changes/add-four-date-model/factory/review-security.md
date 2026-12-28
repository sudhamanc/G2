# Security review (code, re-review after fix round): add-four-date-model

| Item | Value |
|---|---|
| Change | `add-four-date-model` |
| Stage | `review-security` (after tests pass; re-review round) |
| Author | `security-reviewer` |
| Run | `adafbdd8-1212-43c4-8a15-876250d088c0` (attempt 1) |
| Date | 2026-12-28 |
| Digest (before = after) | `8ef800d30d00a9fc8aee2c790537ec231ac3d1789c2ff35cf1ab8167f8c4855d` |
| Test run | `5a144dfe-d95c-4db8-a524-dfb1f0e981a3:1` (validation receipt `ce759496-784e-4eac-8b20-47a4fe518f76:1`) |
| Inputs | `factory/threat-model.md`, `design.md`, `specs/**`, six changed contracts, `factory/test-report.md` (post-fix receipt), `factory/log.md`, the full working-tree diff (branch `change/add-four-date-model`, base `a56c4409`) including the fix-round files: `infra/lib/orchestration-stack.ts` + stack test (CR-1), `services/orchestration/src/orchestration/commands.py` + test (CR-2), `plan_builder.py` + test (CR-3), `docs/runbooks/scheduling-defaults.md`, the new integration regressions |
| Verdict | **PASS** — no blocker or major security finding; three minor advisories unchanged (advisory disposition) |

**Method.** Re-reviewed the whole change against the threat model, not only the fix round. The four files changed since the previous PASS (run `7be39567`, digest `3d6e3421…`) were inspected line by line: `infra/lib/orchestration-stack.ts`, `commands.py` (`apply_amendment`, `_added_item_dates`), `plan_builder.py` (build-time At-Risk raise), `docs/runbooks/scheduling-defaults.md`, plus the new integration regressions. All other security-relevant modules are unchanged from the tree reviewed previously and are re-pinned by the fresh security-suite run below. The implementation digest was captured before and after this review and in both cases equals the assignment digest `8ef800d3…855d`; this stage modified no code or test.

---

## 1. Fix-round delta and its security impact

| CR | Change | Security assessment |
|---|---|---|
| **CR-1** (blocker, restore) | `RouterFunction` gains `GALAXY_PRODUCT_ORDERING_API_URL` (fixed `Fn::Join` of the ProductOrdering API export + `/tmf-api/productOrderingManagement/v5`), `SCHEDULING_DEFAULTS_PARAMETER` / `SCHEDULING_DEFAULTS_TTL_SECONDS`, and one exact-ARN `ssm:GetParameter` statement (`orchestration-stack.ts:393-406, 467-474`); stack test pins router env/role and `ssmDocs` count 4 (`orchestration-stack.test.ts:268-330, 857-910`) | **Positive / no new exposure.** The outbound base URL is fixed stack config (never request- or event-derived) — no SSRF surface. The SSM grant is read-only on the exact parameter ARN (`arn:aws:ssm:us-east-2:…:parameter/galaxy/dev/platform/scheduling-defaults`); the seed CR role remains the only `ssm:PutParameter` holder (verified in `infra/cdk.out`). Auth (JWT + Cedar `orchestrationCommand`/`viewOrchestrationData`, fail closed) on the router is unchanged. Before the fix the read/command paths silently fell back to shipped defaults — a fail-safe fail-open on configuration, now closed so the configured at-risk window and lead time apply. |
| **CR-2** (major, restore) | `commands.apply_amendment` seeds revision-added items from one product-order read (requested/committed dates, forecast, SLA basis + source, at-risk/overdue, derived status, `product_order_item_id`) exactly like `plan_builder`; at-risk items emit one `PlanItemAtRiskRaisedEvent`; a read failure falls back to the plan's stored dates with a warning (`commands.py:1007-1088, 1141-1180, 1250-1272`) | **No new exposure.** The read uses the shared M2M product-order client against the fixed base URL; the exception handler logs only `planId` and the failure type and returns the stored-date fallback (no error detail or payload to the caller). Administered by the same Cedar decision (`orchestrationCommand`) that already gates the amendment command, and by the queue boundary on the coordinator path. New event row is written in the same transaction and passes the shared `assert_no_secrets` envelope guard; reason is the fixed vocabulary. |
| **CR-3** (major, restore) | `plan_builder.build_plan_for_service_order` writes one `PlanItemAtRiskRaisedEvent` per initially At-Risk item in the plan-build transaction and publishes all committed rows post-commit; duplicate build returns the original and publishes nothing (`plan_builder.py:552-578, 602-605`) | **No new exposure.** Payload carries ids, dates, `atRisk` and a fixed reason (`forecast-past-basis`/`forecast-within-window`); `orderid`/`correlationid` populated; envelope guarded. Strengthens I-5/I-8 consistency (one raise per transition; a later clear has a matching raise). |
| Docs | `docs/runbooks/scheduling-defaults.md` adds the router to the reader list | No secret, no credential, no new operator instruction beyond the documented `ssm put-parameter`. |

No new entry point, route, secret, IAM wildcard, dependency or outbound host is introduced by the fix round.

---

## 2. Checks run (this checkout, this run)

| # | Check | Command / inspection | Result |
|---|---|---|---|
| 1 | Implementation digest | `node .factory/…/software-factory.mjs evidence digest add-four-date-model` before and after review | **PASS** — both `8ef800d30d00a9fc8aee2c790537ec231ac3d1789c2ff35cf1ab8167f8c4855d` (equals the assignment) |
| 2 | Security regression suite + secret-scan gate | `uv run pytest tests/security/test_four_date_model_security.py tests/security/test_secret_scan_gate.py -q` | **PASS** — 55 passed, 0 failed (42 security + 13 secret gate; 15 Powertools user-warnings) |
| 3 | Security suite breadth (no weakened assertions) | `grep '^def test'` on `test_four_date_model_security.py`; presence of the previously verified tests | **PASS** — 32 test functions, same set (PATCH mixed-patch deny, override reason/secret not in events or logs, consumer source/type/queue rejection, (orderid, item) mapping, A-1 residual test present) |
| 4 | CDK synth + cdk-nag | `npm run synth --workspace infra` (`cdk synth --quiet`, `AwsSolutionsChecks` policy validation) | **PASS** — all 28 stacks synthesized, no cdk-nag error |
| 5 | Synthesized IAM/env inspection | `infra/cdk.out/Galaxy-dev-Orchestration.template.json` | **PASS** — `RouterFunction` env has `GALAXY_PRODUCT_ORDERING_API_URL` (Fn::Join of ProductOrdering API export + fixed base path), `SCHEDULING_DEFAULTS_PARAMETER`, `SCHEDULING_DEFAULTS_TTL_SECONDS`; `RouterFunctionExecutionRoleDefaultPolicy` adds exactly `ssm:GetParameter` on the parameter ARN; `SchedulingDefaultsSeedFunctionExecutionRoleDefaultPolicy` is the only `ssm:PutParameter` holder; coordinator/sweeper grants unchanged; ProjectManagement stack templates unchanged from the previous review |
| 6 | Node dependency audit | `npm audit --omit=dev` | **PASS** — 0 vulnerabilities |
| 7 | Python dependency audit | `uv export --no-dev --frozen --no-hashes --package galaxy-common --package galaxy-product-ordering --package galaxy-orchestration --package galaxy-project-management --no-emit-workspace` → `uvx pip-audit -r … --no-deps` | **PASS with advisory** — 1 known vulnerability, **moderate** (not high/critical): `pillow 13.0.0`, GHSA-rr9w-vmjp-9cg9 / CVE-2026-137940 (CVSS 4.0 `AV:L/AC:H/UI:P/VA:H`). Pre-existing transitive dependency (`project-management` → `fpdf2` → `pillow`), unchanged by the fix round. Same hash-pinned-export caveat as the previous run (ran on the same pinned set without hashes). SEC-ADV-1 |
| 8 | Secrets / dangerous primitives in changed files | grep for `(api[_-]?key|password|secret|token)\s*[:=]\s*"…"` on `scheduling-defaults.md`, `orchestration-stack.ts`, `commands.py`, `plan_builder.py`; earlier full-tree grep | **PASS** — no hardcoded credential; no `eval`/`exec`/`pickle`/`yaml.load` in new code |
| 9 | CR-2 / CR-3 regression assertions | `tests/integration/test_four_date_model_local.py:1572-1660+` | **PASS** — `test_build_time_at_risk_item_publishes_one_raise_event_and_no_duplicate` (one raise, subject = item, `orderid`/`correlationid` populated, reason `forecast-past-basis`, no duplicate on first sweeper pass), `test_revision_added_items_carry_the_order_four_dates_immediately` |
| 10 | Board inbox | `board threads --open --to security-reviewer --change add-four-date-model --run adafbdd8-…` | None addressed to `security-reviewer`; CR-1/CR-2/CR-3 challenges (m-3834/3835/3836) are `fixed`; open items belong to `code-reviewer` |

---

## 3. Threat-model mitigations verified (code stage)

`Yes` = verified in the delivered code and pinned by a test read in this or the previous round. The fix round changed only the files listed in §1; every other file's state is identical to the previously reviewed tree (digest change confined to those paths) and is re-pinned by the fresh suite run in §2 #2.

| # | Check | Verified | Evidence |
|---|---|---|---|
| C-1 | PATCH check order `authenticate → fields → authorize(setProductOrderCommitmentDate if present, manageProductOrder if any other field/non-object body) → load → state guard → validation`; 401/403/503 leave state, audit-as-change, outbox untouched; deny/503 audited | **Yes** | `orders.py:507-540, 611-664`; `galaxy_common/policy.py:227`. Tests: `test_patch_mixed_patch_denies_order_operations_and_allows_admin`, `test_patch_role_only_caller_is_403_with_no_change_data_or_event`, `test_patch_policy_service_outage_fails_closed_503` |
| C-2 | Exactly one `ProductOrderAttributeValueChangeEvent` only on a date change, same transaction; none on no-change/refused/replay | **Yes** | `orders.py:741-767, 547-563`; `events.py:143-170, 199-224`. Tests: replay/no-second-event, description-only, malformed-date, non-patchable-state |
| C-3 | `KNOWN_EVENT_SOURCES` gains the type; date-refresh reads the current order (not the payload), one event per changed item | **Yes** | `coordinator.py:107-111, 1028-1091`; `upstream_client.py:124-141` (path-encoded id). Tests: source-mismatch rejection, `test_four_date_evaluation.py` |
| C-4 | New `component=orchestration` channel: `sqs:project-management-orch`, queue+DLQ (`maxReceiveCount` 5), ESM, source-prefix rule; branch by queue component + `detail.source` + known type set; malformed/unknown → permanent ack | **Yes** | `project-management-stack.ts:1276-1355, 502-522`; `consumer.py:140-170, 204-225, 269-291, 356-388`. Test: `test_consumer_rejects_unknown_orchestration_source_type_and_wrong_queue` |
| C-5 | Orchestration branch maps by `(orderid, productOrderItemId)` only; unknown item → permanent; unlinked order → transient; `actual_date = max(existing, payload.actualDate)` | **Yes** | `consumer.py:440-500`; `projection.py:1388-1461, 1469-1538`. Tests: `test_consumer_orchestration_branch_maps_by_order_and_item_pair_only`, unlinked-transient integration |
| C-6 | `jeopardy_reason` normalized through `domain._normalize_jeopardy_reason` (≤500, control chars stripped) | **Yes** | `consumer.py:404-414`; `domain/__init__.py:519-522` |
| C-7 | Override routes: `Idempotency-Key` required, 401 → load → resolve customer → `manageProjectData` (fail closed) → closed payload (400, value-free messages) → one transaction | **Yes** | `overrides.py:164-178, 210-220, 1082-1105`; `models.py:565-599, 397-404`; `idempotency.py:103, 154-164`. Tests: missing key, closed-payload rejections, policy outage 503, unauthenticated 401 |
| C-8 | Override `actor` from verified caller; audit context carries target/old/new/reason/action | **Yes** | `overrides.py:133-142, 710-753, 798`; `ForecastOverrideSet` has no `actor` field |
| C-9 | `derivedStatus` filter closed enum, parameterized, with customer-scoped row filter; unknown `fields=` → 400; 403 bodies carry no data | **Yes** | `reads.py:114-146, 1042-1080`; `repository.py:1301-1348`; `test_reads.py:1359, 1412`; security plan-read/override-deny tests |
| C-10 | Scheduling-defaults reader closed model, bounds, boolean rejection, TTL ≤30 s monotonic cache, fallback + metric; exact-ARN `ssm:GetParameter`; seed create-only | **Yes** | `scheduling_config.py:90-107, 191-195, 244-298`; seed `handler.py:76-127`; synth: router/coordinator/sweeper/API/consumer/evaluator read-only exact ARN; seed sole `PutParameter` holder |
| C-11 | Reads never write; persisted `derived_status` only by mutations/sweeps with the outbox rows | **Yes** | `reads.py:409+`, `orchestration/reads.py:417+`; `overrides.py`, `coordinator.py`, `sweeper.py`, `evaluator.py`, `plan_builder.py:540-578`, `commands.py:1141-1272`; boundary-read integration tests |
| C-12 | CDK synth + cdk-nag clean, us-east-2, no VPC/NAT, no hourly-charged resource, queue policy EventBridge + `SourceAccount` + TLS-only deny, exact SSM ARNs, evaluator minimal grants, tags | **Yes** | §2 #4–#5; templates: `ProjectOrchQueuePolicy`, evaluator role (DSQL, secret, exact-ARN SSM only), `ProjectEvaluatorSchedule` `rate(5 minutes)`, router exact-ARN grant (CR-1), `project=galaxy, env=dev, component=…` tags |
| C-13 | Dependency audits | **Yes with advisory** | 0 npm vulnerabilities; 1 moderate pre-existing `pillow` CVE (SEC-ADV-1); no high/critical |
| C-14 | Logs carry identifiers/correlation only; no override reason, payload bodies or secrets | **Yes** | `overrides.py` no logs; `consumer.py:527-572`; `evaluator.py:330-371`; `commands.py:1023-1027` (CR-2 failure log: `planId` + failure type only); `test_override_reason_and_secret_never_appear_in_events_or_logs` |

---

## 4. Common security checks (re-confirmed)

| Check | Finding |
|---|---|
| **SSRF** | No new user-influenced URL. The CR-1 router env and the CR-2/CR-3 reads use the fixed stack-configured ProductOrdering base URL (`Fn::Join` of the API export + fixed path); ids are path-encoded (`upstream_client.py:127,162`); no host is derived from a request or event. Registry, JSONata mappings and simulators untouched. |
| **Callback spoofing / replay** | No callback endpoint added or changed; the new hub registration is an SQS callback; hub rejects `https:` callbacks. |
| **IDOR / tenant isolation** | Overrides resolve the target's owning project customer and decide `manageProjectData` with `assignedCustomers` before any write; denied → 403, no item data; reads keep the delivered row filter + per-item decision; filters/`fields=` never bypass scoping; idempotency keys principal-scoped. |
| **Injection** | Static SQL with bound parameters throughout the new helpers and `list_milestones`; closed-enum filter validated before SQL; no `eval`/`exec`/`pickle`/`yaml` in new code; no template/JSONata surface added. |
| **Secrets** | No new secret or credential; exact-ARN SSM read-only grants except the seed CR role; `assert_no_secrets` guards every new envelope (shared `OutboxWriter`); no secret in code, env, events, audit or step results. |
| **Mass assignment** | `ProductOrderUpdate` / `ForecastOverrideSet` closed (`extra="forbid"`); `expectedCompletionDate` absent from `ProductOrderCreate` (`accept.py:182-203`) so CPQ intake/revision cannot set it; nil rejected in PATCH; derived fields in no write allowlist; no milestone/siteService PATCH; orchestration adds no date-accepting command. |
| **Replay safety** | PATCH/override replay returns the original; consumers dedupe on `eventId` with claim-after-commit and pure-diff projection; `actual_date` only moves forward; duplicate plan build returns the original and publishes nothing (`plan_builder.py:587-600`); DLQ redrive effect-free. |
| **Least-privilege IAM (synth)** | Verified in `infra/cdk.out`: router exact-ARN read-only SSM grant added (CR-1); seed role the only `ssm:PutParameter`; evaluator has no VP/SQS/dedupe/idempotency grant; queue policy account-scoped EventBridge + TLS-only. |
| **Untrusted free text** | Override `reason` bounded, never in events, never logged, only on authorized reads; `jeopardyReason` normalized; forward constraint A-3 remains with the future portal/agent changes. |

---

## 5. Findings

**No blocker or major finding.**

| ID | Severity | Disposition | Owner | Location | Finding | Guidance |
|---|---|---|---|---|---|---|
| SEC-ADV-1 | minor | advisory | backend-developer | `services/project-management/pyproject.toml:12` (transitive `fpdf2` → `pillow 13.0.0`) | **Re-confirmed unchanged.** `pip-audit` reports `pillow 13.0.0` GHSA-rr9w-vmjp-9cg9 / CVE-2026-137940 (MODERATE; CVSS 4.0 `AV:L/AC:H/UI:P/VA:H`, availability-only in `ImageMath` divide/modulo on a crafted mode-`I` image). Transitive through the report-PDF renderer; not introduced by this change and untouched by the fix round. | Bump `pillow` to the patched release in the next dependency update; not a blocker (moderate, local, not high/critical). |
| SEC-ADV-2 | minor | advisory | backend-developer | `services/project-management/src/project_management/overrides.py:893-894, 911-919, 1006-1025` | **Re-confirmed unchanged** (file untouched in the fix round). Site-service override response `siteId` and site-change detection use `site_ids_for_order(...)[0]`; on a multi-site order the response names the first site and a change on another site falls back to the milestone event. Persisted data is consistent (`_recompute_sites` covers all sites) and within the same assigned customer — functional only, no disclosure. | Derive the response site from the item's own site context and evaluate change detection across all sites; forwarded to `code-reviewer` for the correctness verdict. |
| SEC-ADV-3 | minor | advisory | technical-designer | `services/project-management/src/project_management/overrides.py:223-257, 1040-1075` | **Re-confirmed unchanged.** Accepted residual A-1: override target load precedes `manageProjectData` (404 unknown id vs 403 existing), same as the delivered `patchCustomerProject`; UUIDv4 ids make enumeration impractical; the 403 body carries no item data (asserted). | Keep as documented residual; no change required. |

---

## 6. Verdict

**PASS.** The whole change (not only the fix round) meets the threat model and the project's security standards: access control on the PATCH date field, the four override routes, the new reads and the two consumer/registration paths; input validation; secret handling; least-privilege IAM (now including the router's exact-ARN read gate, CR-1); injection, mass-assignment, deserialization and replay safety. The CR-1/CR-2/CR-3 fixes add no new entry point, secret, IAM wildcard, dependency or outbound host; they close a fail-open configuration gap and two event-consistency defects. Digest `8ef800d3…855d` verified before and after; security suite and secret-scan gate 55 passed; synth clean under cdk-nag; dependency audits show no high or critical finding. Residual risk: the accepted A-1 oracle, the pre-existing moderate `pillow` CVE (SEC-ADV-1), the multi-site functional observation (SEC-ADV-2), and the A-3 forward constraint on rendering untrusted override text in future portal/agent changes.

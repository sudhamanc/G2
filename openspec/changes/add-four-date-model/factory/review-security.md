# Security review (code, merged-tree re-review): add-four-date-model

| Item | Value |
|---|---|
| Change | `add-four-date-model` |
| Stage | `review-security` (after tests pass; merged-tree re-review) |
| Author | `security-reviewer` |
| Run | `73aa983b-fc43-41dd-89c1-d0cc98c5f74d` (attempt 1) |
| Date | 2026-12-28 |
| HEAD | `77481982` (merge of `main` into `change/add-four-date-model`: perf `3d768a93`, roadmap merge `04985684`); change base `a56c4409` |
| Digest (before = after) | `fb0bd1138c493c263101adf2f9e59939ed00a342467cdf003b59ae2400fc70b5` |
| Test run | `0b1b2188-26a3-4051-8f7a-891bc8614aa8:1` (validation receipt `ce759496-784e-4eac-8b20-47a4fe518f76:1`) |
| Inputs | `factory/threat-model.md`, `design.md`, `specs/**`, six changed contracts, `factory/test-report.md` (merged-tree receipt), `factory/log.md`, full working-tree diff, `git diff ad2a34a7..HEAD` (merge delta) |
| Verdict | **PASS** — no blocker or major security finding; three minor advisories unchanged (advisory disposition) |

**Method.** Re-reviewed the whole change on the merged tree. The merge delta (`ad2a34a7..HEAD`) was analysed path by path; every four-date-model implementation file (services `product-ordering`/`orchestration`/`project-management` sources and tests, `packages/py-common/src/galaxy_common/scheduling*.py`, `infra/lib/{identity,orchestration,project-management}-stack.ts`, the migration sets, the contracts, the api-clients, the seed lambda) is **byte-identical** to the previously reviewed and passed tree (`git diff ad2a34a7..HEAD -- <paths>` empty; lockfiles unchanged). The shared-code files that main did touch were inspected for security impact (§1). Threat-model checks C-1..C-14 remain verified on the merged tree and are re-pinned by the fresh suite and synth runs (§2). The implementation digest was captured before and after this review and in both cases equals the assignment digest `fb0bd113…70b5`; this stage modified no code or test.

---

## 1. Merged-tree delta and its security impact

`main` brought `3d768a93` (perf) and `04985684` (roadmap). Files in the change's own surface: none changed. Shared/unrelated files changed by the merge and reviewed:

| File (merge delta) | Change | Security assessment |
|---|---|---|
| `infra/lib/constructs/galaxy-python-function.ts` | Local bundling: persistent dependency-export cache keyed by sha256(uv version + service pyproject + workspace pyproject/uv.lock), temp-file rename, exclusion of build/cache dirs (`__pycache__`, `.venv`, `node_modules`, `*.pyc`, …) from the asset | **No security regression.** The `uv export --frozen --no-dev` command and `uv pip install --only-binary :all:` target are unchanged; the export still drops editable workspace lines and excludes the dev group (dev tools never ship). Excluding caches/pyc from the Lambda asset is a hardening (smaller, cleaner asset). The cache lives on the build machine (`GALAXY_BUNDLE_CACHE_DIR` or `os.tmpdir()`); it is a local build-environment artifact, not deployed, and any poisoning would require local write access to the build host. No IAM, env or permission change in the construct. |
| `services/product-ordering/src/product_ordering/accept.py` | Catalog version reads for multiple order items now fetched concurrently (bounded `ThreadPoolExecutor`, `max_workers ≤ 4`), validation still in payload order with the first failing item reported deterministically | **No security regression.** Same `ProductOrderCreate` closed model (`extra="forbid"`, no `expectedCompletionDate`), same catalog client and error mapping; bounded workers cap the fan-out; no new input surface. |
| `services/product-ordering/src/product_ordering/m2m.py` | Module-level token cache guarded by a `threading.Lock`, re-check inside the lock | **No security regression (improvement).** Secret still read from Secrets Manager at runtime only, never logged; error path still names only the exception type; lock prevents duplicate cold-start token exchanges. |
| `services/notifications/src/**`, `services/integration-hub/src/integration_hub/health.py` | Same token-lock pattern in notifications, small health/resolution refactors | Outside this change's surface; no secret handling, authn/authz or IAM change observed in the diff. |
| `scripts/{merge-cdk-outputs,smoke-test,workspace-tasks}.mjs`, `infra/{cdk.json,jest.config.js,eslint.config.mjs,tsconfig.json}`, `.factory/*`, `docs/**`, `.opencode/**` | Tooling, docs, roadmap, factory config | No product security impact; no credential added in scripts/config; `cdk-outputs*.json` excluded from tooling inputs. |
| `package-lock.json`, `uv.lock` | **Unchanged** by the merge | Dependency graph identical to the reviewed tree; SEC-ADV-1 unchanged (see §5). |
| `services/product-catalog`, `service-ordering`, `party-account`, etc. `tests/conftest.py` | Test-harness perf utilities | Tests only. |

No new entry point, route, secret, IAM wildcard, dependency or outbound host is introduced by the merge into this change.

---

## 2. Checks run (this checkout, this run)

| # | Check | Command / inspection | Result |
|---|---|---|---|
| 1 | Implementation digest | `node .factory/…/software-factory.mjs evidence digest add-four-date-model` before and after review | **PASS** — both `fb0bd1138c493c263101adf2f9e59939ed00a342467cdf003b59ae2400fc70b5` (equals the assignment) |
| 2 | Security regression suite + secret-scan gate | `uv run pytest tests/security/test_four_date_model_security.py tests/security/test_secret_scan_gate.py -q` | **PASS** — 55 passed, 0 failed (42 security + 13 secret gate; 15 Powertools user-warnings) |
| 3 | Merge-delta scope | `git diff --stat ad2a34a7..HEAD -- contracts packages services/{orchestration,project-management,product-ordering}/src infra/lib docs` and per-path diffs | **PASS** — four-date-model files untouched; only `accept.py`, `m2m.py`, `galaxy-python-function.ts`, notifications/integration-hub sources and test/tooling/docs changed (assessed in §1); lockfiles unchanged |
| 4 | Merge-delta security inspection | `git diff ad2a34a7..HEAD` on the files in §1; grep for hardcoded secrets in the merge diff | **PASS** — no secret, no authn/authz change, no eval/exec, no URL surface added |
| 5 | CDK synth + cdk-nag | `npm run synth --workspace infra` (`cdk synth --quiet`, `AwsSolutionsChecks`) on the merged tree with the new bundling construct | **PASS** — all 28 stacks synthesized, no cdk-nag error |
| 6 | Synthesized controls inspection | `infra/cdk.out/Galaxy-dev-{Orchestration,ProjectManagement,Identity}.template.json` | **PASS** — `RouterFunction` env has `GALAXY_PRODUCT_ORDERING_API_URL` (Fn::Join API export + fixed base path), `SCHEDULING_DEFAULTS_PARAMETER`, `SCHEDULING_DEFAULTS_TTL_SECONDS`; router/coordinator/sweeper hold `ssm:GetParameter` on the exact parameter ARN only; seed CR role remains the sole `ssm:PutParameter` holder; `ProjectOrchQueuePolicy` = EventBridge principal + `aws:SourceAccount` + `aws:SecureTransport true` allow, explicit `Deny sqs:*` on `SecureTransport false`; evaluator role = DSQL connect, PM M2M secret read, exact-ARN `ssm:GetParameter` only (no VP/SQS/dedupe/idempotency); Identity stack has 11 policies including `setProductOrderCommitmentDate` for `principal is User && roles.contains("orderOperations")` |
| 7 | Node dependency audit | `npm audit --omit=dev` | **PASS** — 0 vulnerabilities |
| 8 | Python dependency audit | `uv export --no-dev --frozen --no-hashes --package galaxy-common --package galaxy-product-ordering --package galaxy-orchestration --package galaxy-project-management --no-emit-workspace` → `uvx pip-audit -r … --no-deps` | **PASS with advisory** — 1 known vulnerability, **moderate** (not high/critical): `pillow 13.0.0`, GHSA-rr9w-vmjp-9cg9 / CVE-2026-137940 (CVSS 4.0 `AV:L/AC:H/UI:P/VA:H`), pre-existing transitive (`project-management` → `fpdf2` → `pillow`), unchanged. (The merged-tree test report's "pip-audit clean" reflects a narrower export; the pinned runtime set of the changed packages still reports this one moderate finding — SEC-ADV-1.) |
| 9 | Threat-model C-1..C-14 | Prior code verification (tree unchanged for all these paths) + fresh suite (check 2) and synth (checks 5–6) | **PASS** — all still verified (see §3) |
| 10 | Board inbox | `board threads --open --to security-reviewer --change add-four-date-model --run 73aa983b-…` | None addressed to `security-reviewer`; open threads belong to `code-reviewer` (m-4213 re-test) and the factory deploy-gate question (m-3900) |

---

## 3. Threat-model mitigations verified (code stage, merged tree)

`Yes` = verified in the delivered code and pinned by a test; the files carrying C-1..C-14 are unchanged since the previously passed reviews (round 1 digest `3d6e3421…`, round 2 digest `8ef800d3…`), and the fresh security-suite run and synth on digest `fb0bd113…` re-pin them.

| # | Check | Verified | Evidence |
|---|---|---|---|
| C-1 | PATCH check order `authenticate → fields → authorize(setProductOrderCommitmentDate if present, manageProductOrder if any other field/non-object body) → load → state guard → validation`; 401/403/503 leave state, audit-as-change, outbox untouched; deny/503 audited | **Yes** | `orders.py:507-540, 611-664`; `galaxy_common/policy.py:227`; tests `test_patch_mixed_patch_denies_order_operations_and_allows_admin`, `test_patch_role_only_caller_is_403_with_no_change_data_or_event`, `test_patch_policy_service_outage_fails_closed_503` |
| C-2 | Exactly one `ProductOrderAttributeValueChangeEvent` only on a date change, same transaction; none on no-change/refused/replay | **Yes** | `orders.py:741-767, 547-563`; `events.py:143-170, 199-224`; replay/no-second-event, description-only, malformed-date, non-patchable-state tests |
| C-3 | `KNOWN_EVENT_SOURCES` gains the type; date-refresh reads the current order (not the payload), one event per changed item | **Yes** | `coordinator.py:107-111, 1028-1091`; `upstream_client.py:124-141`; source-mismatch rejection test, `test_four_date_evaluation.py` |
| C-4 | New `component=orchestration` channel: `sqs:project-management-orch`, queue+DLQ (`maxReceiveCount` 5), ESM, source-prefix rule; branch by queue component + `detail.source` + known type set; malformed/unknown → permanent ack | **Yes** | `project-management-stack.ts:1276-1355, 502-522`; `consumer.py:140-170, 204-225, 269-291, 356-388`; `test_consumer_rejects_unknown_orchestration_source_type_and_wrong_queue` |
| C-5 | Orchestration branch maps by `(orderid, productOrderItemId)` only; unknown item → permanent; unlinked order → transient; `actual_date = max(existing, payload.actualDate)` | **Yes** | `consumer.py:440-500`; `projection.py:1388-1461, 1469-1538`; `test_consumer_orchestration_branch_maps_by_order_and_item_pair_only`, unlinked-transient integration |
| C-6 | `jeopardy_reason` normalized through `domain._normalize_jeopardy_reason` (≤500, control chars stripped) | **Yes** | `consumer.py:404-414`; `domain/__init__.py:519-522` |
| C-7 | Override routes: `Idempotency-Key` required, 401 → load → resolve customer → `manageProjectData` (fail closed) → closed payload (400, value-free messages) → one transaction | **Yes** | `overrides.py:164-178, 210-220, 1082-1105`; `models.py:565-599, 397-404`; `idempotency.py:103, 154-164`; missing-key, closed-payload, policy-outage, unauthenticated tests |
| C-8 | Override `actor` from verified caller; audit context carries target/old/new/reason/action | **Yes** | `overrides.py:133-142, 710-753, 798`; `ForecastOverrideSet` has no `actor` field |
| C-9 | `derivedStatus` filter closed enum, parameterized, with customer-scoped row filter; unknown `fields=` → 400; 403 bodies carry no data | **Yes** | `reads.py:114-146, 1042-1080`; `repository.py:1301-1348`; `test_reads.py:1359, 1412`; plan-read/override-deny security tests |
| C-10 | Scheduling-defaults reader closed model, bounds, boolean rejection, TTL ≤30 s monotonic cache, fallback + metric; exact-ARN `ssm:GetParameter`; seed create-only | **Yes** | `scheduling_config.py:90-107, 191-195, 244-298`; seed `handler.py:76-127`; synth templates (§2 #6): router/coordinator/sweeper/API/consumer/evaluator read-only exact ARN, seed sole `PutParameter` holder |
| C-11 | Reads never write; persisted `derived_status` only by mutations/sweeps with the outbox rows | **Yes** | `reads.py:409+`, `orchestration/reads.py:417+`; `overrides.py`, `coordinator.py`, `sweeper.py`, `evaluator.py`, `plan_builder.py:540-578`, `commands.py:1141-1272`; boundary-read integration tests |
| C-12 | CDK synth + cdk-nag clean, us-east-2, no VPC/NAT, no hourly-charged resource, queue policy EventBridge + `SourceAccount` + TLS-only deny, exact SSM ARNs, evaluator minimal grants, tags | **Yes** | §2 #5–#6; `ProjectOrchQueuePolicy`, evaluator role, `ProjectEvaluatorSchedule` `rate(5 minutes)`, router exact-ARN grant (CR-1), Cedar policy count 11 with `setProductOrderCommitmentDate` |
| C-13 | Dependency audits | **Yes with advisory** | 0 npm vulnerabilities; 1 moderate pre-existing `pillow` CVE (SEC-ADV-1); no high/critical |
| C-14 | Logs carry identifiers/correlation only; no override reason, payload bodies or secrets | **Yes** | `overrides.py` no logs; `consumer.py:527-572`; `evaluator.py:330-371`; `commands.py:1023-1027`; `test_override_reason_and_secret_never_appear_in_events_or_logs`; secret-scan gate 13 passed |

Fix-round state retained on the merged tree (verified in round 2, files unchanged): **CR-1** router env + exact-ARN read-only SSM grant; **CR-2** amendment-added items seeded from one product-order read with a stored-date fallback and identifier-only warning log; **CR-3** one guarded `PlanItemAtRiskRaisedEvent` per build-time At-Risk item in the plan-build transaction.

---

## 4. Common security checks (re-confirmed on the merged tree)

| Check | Finding |
|---|---|
| **SSRF** | No new user-influenced URL. All product-order reads use the fixed stack-configured base URL (`Fn::Join` of the ProductOrdering API export + fixed path); ids are path-encoded (`upstream_client.py:127,162`). Registry, JSONata mappings and simulators untouched by this change; merge adds no URL surface. |
| **Callback spoofing / replay** | No callback endpoint added or changed; the new hub registration is an SQS callback; hub rejects `https:` callbacks. |
| **IDOR / tenant isolation** | Overrides resolve the target's owning project customer and decide `manageProjectData` with `assignedCustomers` before any write (deny → 403, no item data); reads keep the delivered row filter + per-item decision; filters/`fields=` never bypass scoping; idempotency keys principal-scoped. |
| **Injection** | Static SQL with bound parameters throughout the new helpers and `list_milestones`; closed-enum filter validated before SQL; no `eval`/`exec`/`pickle`/`yaml` in new code; no template/JSONata surface added. |
| **Secrets** | No new secret or credential; exact-ARN SSM read-only grants except the seed CR role; `assert_no_secrets` guards every new envelope; no secret in code, env, events, audit or step results; merge's token-lock changes keep the secret read from Secrets Manager at runtime and never log it. |
| **Mass assignment** | `ProductOrderUpdate` / `ForecastOverrideSet` closed (`extra="forbid"`); `expectedCompletionDate` absent from `ProductOrderCreate` (`accept.py:182-203`, unchanged by the merge) so CPQ intake/revision cannot set it; nil rejected in PATCH; derived fields in no write allowlist; no milestone/siteService PATCH; orchestration adds no date-accepting command. |
| **Replay safety** | PATCH/override replay returns the original; consumers dedupe on `eventId` with claim-after-commit and pure-diff projection; `actual_date` only moves forward; duplicate plan build returns the original and publishes nothing; DLQ redrive effect-free. |
| **Least-privilege IAM (synth)** | Verified in `infra/cdk.out` (§2 #6): router exact-ARN read-only SSM grant; seed role the only `ssm:PutParameter`; evaluator has no VP/SQS/dedupe/idempotency grant; queue policy account-scoped EventBridge + TLS-only; Cedar commitment policy unchanged. |
| **Untrusted free text** | Override `reason` bounded, never in events, never logged, only on authorized reads; `jeopardyReason` normalized; forward constraint A-3 remains with the future portal/agent changes. |
| **Build/supply chain** | Merge excludes build caches and `*.pyc` from Lambda assets; dependency export remains `uv export --frozen --no-dev`; lockfiles unchanged. |

---

## 5. Findings

**No blocker or major finding.**

| ID | Severity | Disposition | Owner | Location | Finding | Guidance |
|---|---|---|---|---|---|---|
| SEC-ADV-1 | minor | advisory | backend-developer | `services/project-management/pyproject.toml:12` (transitive `fpdf2` → `pillow 13.0.0`) | **Re-confirmed unchanged** (this run, merged tree): `pip-audit` reports `pillow 13.0.0` GHSA-rr9w-vmjp-9cg9 / CVE-2026-137940 (MODERATE; CVSS 4.0 `AV:L/AC:H/UI:P/VA:H`, availability-only in `ImageMath` divide/modulo on a crafted mode-`I` image). Transitive through the report-PDF renderer; not introduced by this change and lockfiles are unchanged by the merge. | Bump `pillow` to the patched release in the next dependency update; not a blocker (moderate, local, not high/critical). |
| SEC-ADV-2 | minor | advisory | backend-developer | `services/project-management/src/project_management/overrides.py:893-894, 911-919, 1006-1025` | **Re-confirmed unchanged** (file untouched by the merge). Site-service override response `siteId` and site-change detection use `site_ids_for_order(...)[0]`; on a multi-site order the response names the first site and a change on another site falls back to the milestone event. Persisted data is consistent (`_recompute_sites` covers all sites) and within the same assigned customer — functional only, no disclosure. | Derive the response site from the item's own site context and evaluate change detection across all sites; already forwarded to `code-reviewer`. |
| SEC-ADV-3 | minor | advisory | technical-designer | `services/project-management/src/project_management/overrides.py:223-257, 1040-1075` | **Re-confirmed unchanged.** Accepted residual A-1: override target load precedes `manageProjectData` (404 unknown id vs 403 existing), same as the delivered `patchCustomerProject`; UUIDv4 ids make enumeration impractical; the 403 body carries no item data (asserted). | Keep as documented residual; no change required. |

---

## 6. Verdict

**PASS.** On the merged tree (`HEAD 77481982`, digest `fb0bd113…70b5`) the whole change still meets the threat model and the project's security standards: access control on the PATCH date field, the four override routes, the new reads and the two consumer/registration paths; input validation; secret handling; least-privilege IAM; injection, mass-assignment, deserialization, replay and build-asset hygiene. The main merge touched no four-date-model file and introduced no new entry point, secret, dependency, IAM wildcard or outbound host; the shared changes it did bring (bounded concurrent catalog reads, token-lock caching, cached/excluded Lambda bundling) carry no security regression. Digest verified before and after; security suite and secret-scan gate 55 passed; synth clean under cdk-nag with template inspection; npm audit 0 vulnerabilities; pip-audit unchanged single moderate pre-existing `pillow` CVE. Residual risk: the accepted A-1 oracle, the pre-existing moderate `pillow` CVE (SEC-ADV-1), the multi-site functional observation (SEC-ADV-2), and the A-3 forward constraint on rendering untrusted override text in future portal/agent changes.

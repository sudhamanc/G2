# Test report: add-model-registry

Verdict: **PASS** (real-AWS leg 7.3 run green against dev 2026-12-08 11:21 UTC — 12/12; defects test-1/test-2 fixed, test-3 answered by the devops fix batch)
Run: 2026-12-08 11:21 UTC · c923f26 (branch `change/add-model-registry`)

## Regression re-run (fix batch + contract 400s) — 2026-12-08 09:42 UTC

Fixes under test: c7019d7 (SSRF IP-pinning), b9477ff (changedFields omitted when
null — test-1), a358f4e (dead config wired), 7381176 (Cedar strings aligned —
test-3), 30f28c0 (race guard), ec59b80 (contract 400s declared — test-2).

| Suite | Command | Passed | Failed | Skipped | Result |
|---|---|---|---|---|---|
| Contract — Schemathesis conformance (all 16 operations) | `uv run --with schemathesis pytest tests/contract/test_model_registry_contract.py -q` | **73** (16/16 operations + 57 explicit shape tests) | 0 | 0 | **GREEN** — the 8 previously failing operations (ST103 ×7 + ST108 ×1) now pass |
| Unit | `uv run --with pytest-cov pytest services/model-registry/tests -q --cov=model_registry` | 200 | 0 | 0 | green (was 190 pre-fix; +10 from the fix batch) |
| Security | `uv run pytest tests/security/test_model_registry_security.py -q` | 20 | 0 | 1 | green (skip = cedarpy-gated) |
| Security — real Cedar engine | `uv run --with cedarpy pytest tests/security/test_model_registry_security.py -q` | 21 | 0 | 0 | green |
| Spec validation | `npx openspec validate add-model-registry --strict` | — | — | — | valid (contract change ec59b80 included) |

Coverage after the fix batch: `model_registry` **92%** lines (1114 stmts, 94
miss; per module: audit 100, bindings 95, config 88, deps 96, domain 82, events
96, m2m 98, profiles 96, repository 98, resolution 95, router 96, tmf_helpers
85) — above the 80% threshold. No regression from the fixes.

Fast-track (risk-based) test hardening per tasks.md group 7: the defect-catching
tiers ran in full — contract tests (Schemathesis + explicit shape tests),
security tests (the R2/R3 build-verify obligations + T-1…T-12 legs), the unit
suite with coverage, and the dependency audits. The real-AWS integration leg
(task 7.3) runs **after** the deploy (task 9.1) — noted below for the factory,
not ticked.

## Suites

| Suite | Command | Passed | Failed | Skipped | Notes |
|---|---|---|---|---|---|
| Unit (`services/model-registry/tests`) | `uv run --with pytest-cov pytest services/model-registry/tests -q --cov=model_registry` | 190 | 0 | 0 | 1.3 s |
| Contract — explicit shape tests | `uv run --with schemathesis pytest tests/contract/test_model_registry_contract.py -k "not conforms"` | 57 | 0 | 0 | deterministic pins |
| Contract — Schemathesis conformance | same module, all 16 operations | 8 | **8** | 0 | ST103 ×7 + ST108 ×1 → defects test-2 / test-1 |
| Security | `uv run pytest tests/security/test_model_registry_security.py -q` | 20 | 0 | 1 | the skip is the cedarpy-gated real-Cedar test |
| Security — real Cedar engine | `uv run --with cedarpy pytest tests/security/test_model_registry_security.py -q` | 21 | 0 | 0 | m-0015 lesson: the Rust Cedar engine decides the deployed policy matrix |
| Dependency audits | `uv run --with pip-audit pip-audit`; `npm audit` | — | — | — | pip-audit: **no known vulnerabilities** (local workspace packages not on PyPI — expected). npm audit: **22 vulnerabilities, all pre-existing dev-tool findings** (jest/babel/glob/minimatch/tar chain + `@fission-ai/openspec`→`skills`→`tar`), identical count and content to the recorded baseline in `add-inventory-sync`/`add-party-account` test reports; `npm audit fix --force` would downgrade the pinned OpenSpec CLI — recorded with justification, not fixed (the established precedent). |
| Spec validation | `npx openspec validate add-model-registry --strict` | — | — | — | **valid** |
| Lint | `uv run ruff check` on the new test files | — | — | — | clean (after `--fix`) |

## Coverage (threshold 80% lines — changed package `model_registry`)

| Package | Lines % | Notes |
|---|---|---|
| `model_registry` | **93%** | 1078 stmts, 80 miss. Per module: audit 100, bindings 95, config 85, deps 96, domain 86, events 96, m2m 98, profiles 96, repository 98, resolution 95, router 96, tmf_helpers 85. |

## Traceability (all 30 spec-delta scenarios)

Unit tests: `services/model-registry/tests/`. Contract tests:
`tests/contract/test_model_registry_contract.py`. Security tests:
`tests/security/test_model_registry_security.py`.

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | Profiles are managed as named records | Profile is created and retrievable by name | `test_profiles.py::test_create_profile_happy_path`, `test_profiles.py::test_duplicate_profile_name_is_409_naming_the_existing`; contract `test_create_profile_returns_the_created_resource`, `test_duplicate_profile_name_is_409_naming_the_existing` | PASS |
| 2 | Profiles are managed as named records | Invalid profile is rejected | `test_domain.py::test_missing_or_invalid_field_is_400_naming_it`, `::test_unknown_auth_type_is_400_naming_it`, `::test_non_positive_timeout_is_400_naming_it`, `::test_non_positive_max_tokens_is_400_naming_it`, `::test_nonexistent_fallback_is_400_naming_it`; `test_profiles.py::test_invalid_profile_is_400_naming_the_field`; contract `test_invalid_profile_is_400_naming_the_field` | PASS |
| 3 | Profiles are managed as named records | Update changes only the addressed fields | `test_profiles.py::test_patch_changes_only_addressed_fields`; `test_repository.py::test_update_profile_changes_only_the_addressed_fields` | PASS |
| 4 | Profiles are managed as named records | Non-admin mutation is forbidden | `test_profiles.py::test_non_admin_create_is_403_with_no_side_effect`, `::test_client_create_is_403`; `test_resolution_bindings.py::test_non_admin_binding_mutation_is_403`; security `test_r3_non_admin_mutations_are_403_with_no_side_effect` (deployed-Cedar semantics, no side effect) | PASS |
| 5 | Profiles are managed as named records | Unauthenticated access is rejected | `test_router.py::test_unauthenticated_access_is_401_tmf_shape`; contract `test_unauthenticated_request_is_rejected_with_tmf_401` (all 16 operations) | PASS |
| 6 | Credentials exist only as secret references | Response never contains the credential | `test_domain.py::test_resolution_returns_full_config_without_credential`; `test_m2m.py::test_secret_and_token_appear_in_no_log_record`; security `test_r3_resolution_and_reads_never_return_a_credential_value` | PASS |
| 7 | Credentials exist only as secret references | Credential value submission is refused | `test_domain.py::test_credential_value_submission_is_refused_400_never_echoed`, `::test_validate_profile_fields_refuses_credential_value`; contract `test_credential_value_submission_is_refused` | PASS |
| 8 | Credentials exist only as secret references | Secret reference rotation takes effect without exposing values | `test_profiles.py::test_patch_secret_reference_rotation_records_identifiers_only`; `test_audit.py::test_secret_reference_rotation_audit_records_identifiers_only`; security `test_e_secret_reference_rotation_records_identifiers_only` | PASS |
| 9 | Credentials exist only as secret references | Dangling secret reference is reported | `test_domain.py::test_resolution_missing_secret_is_409_secret_reference_missing`; `test_resolution_bindings.py::test_resolution_three_distinguishable_failures`; contract `test_resolution_failure_modes_are_distinguishable` | PASS |
| 10 | Agents bind to profiles by name only | Agent's effective profile comes from its binding | `test_resolution_bindings.py::test_create_binding_happy_path`, `::test_list_bindings_agent_filter`, `::test_resolution_returns_full_config` (the runtime composes binding → resolution — the runtime leg is change 8, design R5) | PASS (this-change half) |
| 11 | Agents bind to profiles by name only | Rebinding an agent takes effect with no deploy | `test_resolution_bindings.py::test_rebind_takes_effect_with_no_deploy`; contract `test_rebind_takes_effect_and_is_audited` | PASS |
| 12 | Agents bind to profiles by name only | Binding to a nonexistent profile is refused | `test_resolution_bindings.py::test_binding_to_nonexistent_profile_is_400_naming_it`; contract `test_binding_to_nonexistent_profile_is_400_naming_it` | PASS |
| 13 | Agents bind to profiles by name only | Unknown profile name fails clearly | `test_domain.py::test_resolution_unknown_profile_is_404_profile_not_found`; contract `test_resolution_failure_modes_are_distinguishable` (turbo → 404) | PASS |
| 14 | Fallback profile is used on primary failure | Primary timeout falls back | **(a) this change:** resolution carries the fallback name — `test_domain.py::test_resolution_returns_full_config_without_credential`; contract `test_resolution_returns_full_runtime_configuration`. **(b) runtime log + metric on the retry: change 8** (design R5 — the split is deliberate, not an omission) | PASS (a); recorded for 8 (b) |
| 15 | Fallback profile is used on primary failure | Fallback cycle is rejected | `test_domain.py::test_two_profile_cycle_is_reported`, `::test_transitive_cycle_is_reported_and_walk_terminates`, `::test_self_reference_is_rejected`; `test_profiles.py::test_patch_cycle_is_400_reporting_the_cycle` | PASS |
| 16 | Fallback profile is used on primary failure | Missing fallback stops the chain | **(a) this change:** the chain walk terminates on a missing/acyclic tail — `test_domain.py::test_acyclic_chain_passes`, `::test_nonexistent_fallback_is_400_naming_it`. **(b) the runtime retry reports both attempts' reasons and stops: change 8** (design R5) | PASS (a); recorded for 8 (b) |
| 17 | Profiles can be disabled without deletion | Deactivated profile is refused | `test_domain.py::test_resolution_deactivated_profile_is_409_profile_deactivated`; `test_profiles.py::test_deactivate_then_activate`; contract `test_deactivate_announces_a_state_change_event` (resolution after deactivate → 409) | PASS |
| 18 | Profiles can be disabled without deletion | Deleting a referenced profile is refused | `test_profiles.py::test_delete_referenced_profile_is_409_naming_the_binding`, `::test_delete_referenced_by_fallback_is_409`; contract `test_delete_referenced_profile_is_409_naming_the_binding` | PASS |
| 19 | Profile changes are audited | Update is auditable | `test_audit.py::test_admin_reads_the_trail`; `test_profiles.py::test_patch_changes_only_addressed_fields` (audit written in the same transaction); contract `test_audit_list_newest_first_with_filters` | PASS |
| 20 | Profile changes are audited | Rebinding is auditable | `test_audit.py::test_rebind_audit_records_old_and_new_profile_names`; contract `test_rebind_takes_effect_and_is_audited` | PASS |
| 21 | Profile changes are audited | Audit trail is admin-only | `test_audit.py::test_audit_is_admin_only_403_no_records`; security `test_r3_non_admin_mutations_are_403_with_no_side_effect` (audit GET → 403, no records) | PASS |
| 22 | Profiles resolve to runtime model configuration | Resolution returns the full runtime configuration | `test_domain.py::test_resolution_returns_full_config_without_credential`; `test_resolution_bindings.py::test_resolution_returns_full_config`; contract `test_resolution_returns_full_runtime_configuration` | PASS |
| 23 | Profiles resolve to runtime model configuration | Resolution is repeatable and side-effect free | `test_resolution_bindings.py::test_resolution_repeatable_and_side_effect_free` | PASS |
| 24 | Profiles resolve to runtime model configuration | Resolution failure modes are distinguishable | `test_domain.py::test_resolution_failure_modes_are_distinguishable`; `test_resolution_bindings.py::test_resolution_three_distinguishable_failures`; contract `test_resolution_failure_modes_are_distinguishable` | PASS |
| 25 | Profile connectivity is testable before use | Healthy profile passes the test | `test_domain.py::test_probe_healthy_on_2xx`, `::test_probe_against_local_http_server_fixture`; `test_profiles.py::test_test_profile_healthy`; contract `test_test_profile_healthy_shape_and_no_side_effect`; security `test_r2_connectivity_test_never_leaks_the_credential` | PASS |
| 26 | Profile connectivity is testable before use | Unreachable provider reports unhealthy with reason | `test_domain.py::test_probe_timeout_reason`, `::test_probe_connection_error_is_unreachable`, `::test_probe_401_is_authentication_failed`, `::test_probe_other_status_is_provider_error`; security `test_r2_provider_failure_reason_never_echoed_with_credential`, `test_r2_authentication_failed_reason_on_401_status` | PASS |
| 27 | Profile connectivity is testable before use | Test operation is admin-only | `test_profiles.py::test_test_profile_non_admin_is_403_with_no_provider_call`; security `test_r3_non_admin_mutations_are_403_with_no_side_effect` (test op → 403, zero provider calls, secret never fetched) | PASS |
| 28 | Profile and binding changes are announced on the event hub | Profile state change is announced | `test_events.py::test_profile_state_change_spec_construction`, `::test_outbox_row_written_in_the_mutation_transaction`; contract `test_deactivate_announces_a_state_change_event` | PASS |
| 29 | Profile and binding changes are announced on the event hub | Rebinding is announced | `test_events.py::test_binding_change_spec_construction`; contract `test_rebind_announces_a_binding_change_event` | PASS |
| 30 | Profile and binding changes are announced on the event hub | Event is published exactly once per committed change | `test_events.py::test_publish_success_marks_the_row`, `::test_aborted_transaction_never_double_publishes`, `::test_publish_failure_is_absorbed_and_the_row_stays_unpublished` (sweeper republishes; consumers dedupe on `eventId`); security `test_f_aborted_transaction_never_double_publishes` | PASS |

**30/30 scenarios mapped; every mapped test passes.** The two runtime-side halves
(scenarios 10/14/16(b)) belong to roadmap change 8 per design R5 and are recorded
above so the split is deliberate, not an omission.

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| test-1 | **major** — **RESOLVED** (b9477ff; conformance re-run green 09:42 UTC) | (contract conformance — `RegistryAuditEntry` schema) | `uv run --with schemathesis pytest tests/contract/test_model_registry_contract.py -k conforms` → `GET /registryAuditEntry` ST108; or: create + delete an unreferenced profile, then `GET /registryAuditEntry` | the 200 response validates against the contract: `changedFields` is `type: array` when present (the contract marks nullability explicitly elsewhere — `targetName`, `reason`) | `audit_entry_to_resource` emits `"changedFields": null` for entries whose `changed_fields` is NULL (every **profile-delete** audit entry — `profiles.py` writes `changed_fields=None`), violating the declared schema (ST108: `null is not of type "array"`) | `services/model-registry/src/model_registry/tmf_helpers.py` (`audit_entry_to_resource`, line ~252) | backend-developer |
| test-2 | minor — **RESOLVED** (ec59b80; conformance re-run green 09:42 UTC) | (contract conformance — ST103 undocumented 400) | `uv run --with schemathesis pytest tests/contract/test_model_registry_contract.py -k conforms` → 7 operations ST103 | every status the handler can return is declared. The handler correctly answers a documented TMF 400 on: `deleteModelProfile` / `activateModelProfile` / `deactivateModelProfile` / `deleteAgentModelBinding` (missing/whitespace `Idempotency-Key` → `MissingIdempotencyKey` — the contract's own `BadRequest` description documents this reason), `getModelProfile` / `getAgentModelBinding` (unknown `fields=` attribute), `resolveModelProfile` (malformed name path segment) | those 7 operations declare no `400` response, so the correct 400 is an "undocumented status code" (ST103). Precedent: the service-catalog contract declares `400` on its DELETE operations | `contracts/openapi/model-registry.yaml` (add `"400": $ref BadRequest` to the 7 operations) | technical-designer |
| test-3 | minor — **RESOLVED** (7381176 aligned the Cedar resource strings; security suite green with the real Cedar engine) | (red-flag — Cedar resource-string drift; no runtime impact, VP validation OFF) | read `infra/lib/identity-stack.ts` (`buildCedarSchema`) vs the service's `resource=` strings | the stack comment claims the schema resource types "match the delivered service's Cedar `resource=` strings" | the handler passes `resource="ModelRegistry"` (reads/resolution) and `resource="RegistryAudit"` (audit), but the schema declares entity types `ModelProfile`, `AgentModelBinding`, `ModelRegistryAudit` — `ModelRegistry` and `RegistryAudit` are undeclared. Harmless while VP validation is OFF; it would break the moment validation is enabled | `infra/lib/identity-stack.ts` (schema) and/or `services/model-registry/src/model_registry/{profiles,resolution,bindings,audit}.py` (resource strings) | devops-engineer (align the schema) — posted as a board red-flag |

**Schemathesis note (test-2, resolution leg):** the generated failing case for
`GET /modelProfileResolution/{name}` carried a 130-char name although the
contract declares `maxLength: 128` — a Schemathesis boundary artifact. The
handler's 400 is still correct behavior and the operation still declares no 400,
so the defect stands; the other six ST103 legs are unambiguously schema-valid
requests (whitespace-only `Idempotency-Key` satisfies `minLength: 1`).

## R2/R3 build-verify obligations (threat-model §5) — verified

- **R2/T-2 (connectivity test never leaks the credential):** sentinel credential
  in no log record, exception message, response or trace on the healthy,
  OSError-unreachable and timeout legs; the fixed reason set only; the value is
  fetched exactly once; the profile record is unchanged
  (`test_r2_*`, unit `test_probe_credential_never_appears_*`). **Verified.**
- **R3/T-3 (resolution returns identifiers, never a value; gates fail closed):**
  resolution/read responses carry no credential value; non-admin → 403 on every
  mutation/test/audit with no side effect (no provider call, no row, no event,
  secret never fetched); policy outage → 503 `PolicyServiceUnavailable`, never
  allow; the deployed Cedar matrix verified with the **real Rust Cedar engine**
  (cedarpy) and a faithful `DeployedCedarSemantics` stand-in. **Verified.**
- T-4 SSRF (metadata/RFC1918/loopback rejected **before** connect), T-5
  immutability, T-6 fail-closed outbox guard + rotation identifiers, T-11
  correlation propagation, T-12 no-dup/no-double-publish: **verified**
  (`test_c_*`, `test_d_*`, `test_e_*`, `test_f_*`, `test_g_*` + unit suite).
  **Open review finding (not a test defect):** review-code-1/SEC-01 — the
  production `_pinned_transport` validates the resolved IPs but connects by
  hostname (DNS-rebinding TOCTOU); no test exercises it (all tests inject the
  transport seam). The rebinding test belongs to the backend-developer fix
  (board m-0781/m-0785); the seam-based SSRF legs above remain valid.

## Agent evals

No agent work in this change (internal capability; the agent/MCP seam is roadmap
change 8/12 per the proposal's Out of scope) — **pending, N/A for this change**.

## Real-AWS leg (task 7.3) — RUN GREEN against dev — 2026-12-08 11:21 UTC

`tests/integration/test_model_registry_dev.py` (task 7.3) ran against the
deployed dev stack (`Galaxy-dev-ModelRegistry`, `Galaxy-dev-EventHub`,
`Galaxy-dev-Identity`, `Galaxy-dev-ComponentIdentities` from
`infra/cdk-outputs.dev.json`); secrets read from Secrets Manager at run time.
**12/12 passed** (`GALAXY_RUN_CLOUD_TESTS=1 uv run pytest
tests/integration/test_model_registry_dev.py -q` → `12 passed in 76.21s`).

| Leg | Checks | Result |
|---|---|---|
| 1. health | Baseline health endpoint `200` `status:ok` | ✅ |
| 2. unauthenticated | three TMF `401` probes (list / resolve / bindings), no token | ✅ |
| 3. M2M client/secret | model-registry M2M client-credentials grant issues a token (hub-publish identity, ADR-0004) | ✅ |
| 4. admin round-trip | create → resolve → bind → rebind → test → deactivate; resolution after rebind returns the new profile (no deploy); duplicate name `409`; delete-of-referenced `409` naming the binding; three distinguishable resolution failures (`404 ProfileNotFound` / `409 ProfileDeactivated` / `409 SecretReferenceMissing`); rotation via the secret **reference** (audit records identifiers, never a value) | ✅ |
| 5. non-admin / audit | PM `403` on every mutation + the connectivity test with **no side effect** (counts unchanged, no row, no audit entry); reads allowed; audit admin-only | ✅ |
| 6. hub events | listener `component=model-registry` (never `eventType`) receives exactly one `ModelProfileStateChangeEvent` / `AgentModelBindingChangeEvent` per mutation, no `orderid`, no credential value | ✅ |
| 7. connectivity probe | healthy / providerError / authenticationFailed / SSRF-blocked (`unreachable`, rejected before connect); result never carries the credential value | ✅ |

**Event-leg finding (raised on the board, not a model-registry defect).** The
registration ack's activation canary proves delivery to the **probe** queue
(*before* `swap_targets`), but the ack returns right after the target swap, and
EventBridge needs a few seconds to propagate the new target to matching — an
event published in that post-swap window is lost (observed: a ~5 s settle still
lost events; ~20 s was reliable; the same-name retry then hit SQS's 60 s
post-deletion queue-name cooldown, `QueueNameInCooldown`). The suite works
around it in the test (registration retry with a **fresh** queue name + a
post-ack settle); the underlying activation gap is an **event-hub** concern
(backend-developer) — see the board red-flag. model-registry itself publishes
correctly (hub `202`, correct envelope, no double-publish).

**Timeout leg** stays unit-only (design §13 R4): no deterministic public
endpoint hangs beyond the deployed 10 s probe bound
(`GALAXY_CONNECTIVITY_TEST_TIMEOUT_S=10`), and the SSRF guard blocks every
non-routable range before connecting — recorded so the split is deliberate.

Task 7.3 is ticked.

## Pre-existing observation (not a defect of this change)

A **full-suite** contract run (`uv run --with schemathesis --with moto pytest
tests/contract -q`) fails **4 party-account tests**
(`test_resolution_result_shape`, `test_collection_paging_headers_and_fields_selection`,
`test_admin_sees_all_customers`, `test_unresolved_references_reported_not_guessed`)
**even with the model-registry modules removed** (verified on this branch
without them): the last-imported harness's caller injection wins
process-wide, and `test_party_account_contract.py` does not wrap its explicit
tests in its harness's `caller_injection()` (the service-ordering/integration-hub
modules do). Pre-existing on the branch — posted as a red-flag for the factory;
the model-registry modules are isolated (`caller_injection()` autouse fixtures)
and add no interference (full-suite delta with vs without them: only the 8
known test-1/test-2 conformance failures).

## Re-test plan (after fixes) — DONE except the post-deploy leg

1. ~~backend-developer fixes test-1 (omit `changedFields` when null)~~ → done
   (b9477ff); unit suite + contract module re-run green (09:42 UTC).
2. ~~technical-designer fixes test-2 (declare the 400s)~~ → done (ec59b80);
   Schemathesis conformance re-run: **16/16 operations green**.
3. ~~devops-engineer answers the test-3 red-flag~~ → done (7381176); security
   suite green with the real Cedar engine.
4. Post-deploy: run task 7.3 against dev — **still pending, scheduled after 9.1**
   (not run here per the handoff).
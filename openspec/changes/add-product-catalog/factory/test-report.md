# Test report: add-product-catalog

Verdict: **PASS** — complete. The three contract-conformance defects from cycle 1 (D-1…D-3, all minor) are **fixed and verified** (contract suite 91/91, product-catalog 40/40); the unit suite is **189 passed @ 96% coverage** (threshold 80%); the dependency audits are clean/recorded; and the **task-7.2 real-AWS integration suite is written and green (5/5 against the deployed dev environment)** — scenario 13 ("A registered listener receives the event") and the real-AWS branch of scenario 9 are now proven. **All 28 spec-delta scenarios map to passing tests.**

Run (task 7.2 integration): 2026-12-06 · `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_product_catalog_dev.py -q` → **5 passed in 30.66s** (deployed dev: `Galaxy-dev-ProductCatalog` + `Galaxy-dev-EventHub` + `Galaxy-dev-ComponentIdentities`, ADR-0004 topology)
Run (re-test): 2026-12-05T09:52Z · `7499acd` (branch `change/add-identity-access`; fixes `db29ded` + `f7a46dd` + `1e9dfe9` in history) · Schemathesis 4.35.0, moto 5.2.6, Python 3.13.15
Run (cycle 1, superseded): 2026-12-05T09:44Z · `c28cfd9` · contract 87/91 (4 failures = D-1…D-3)

## Re-test (build⇄test cycle 1 confirmation)

| Fix | Commit | Verification |
|---|---|---|
| D-1 — contract documents `400` on `GET`/`DELETE /productSpecification/{id}` (TM-03 boundary) | `db29ded` (technical-designer) | ST103 gone: the two item operations' Schemathesis conformance cases pass; the 400 shape is contract-documented |
| D-2 — empty `name` filter rejected with 400 `InvalidInput` | `f7a46dd` (backend-developer) | ST201 gone on `GET /productSpecification`; new unit tests `test_list_rejects_empty_name_filter`, `test_list_non_empty_name_filter_still_works` |
| D-3 — service-link reference fields type-validated (`@type`/`id`/`href` must be strings) | `f7a46dd` (backend-developer) | ST201 gone on `POST /productSpecification` and `POST /{id}/serviceLink`; new unit tests `test_non_string_atype_in_service_spec_ref_rejected`, `test_non_string_id_in_service_spec_ref_rejected`, `test_non_string_href_in_service_spec_ref_rejected`, `test_string_reference_fields_still_pass`, `test_create_rejects_non_string_service_link_ref`, `test_service_link_rejects_non_string_ref` |
| (context) event-hub ruff I001 fix unblocking the root lint gate | `1e9dfe9` (backend-developer) | not part of this change's gate; noted for the record |

Re-test results (clean run, post-merge): contract `uv run --with schemathesis pytest tests/contract -q` → **91 passed, 0 failed** (run twice — deterministic, `derandomize=True`); product-catalog unit → **189 passed** (181 + the 8 fix tests), coverage **96%**; py-common → **160 passed @ 92%**.

## 0. Scope of this report (build group 7, pre-deploy)

- **7.1** contract tests — written: `tests/contract/product_catalog_wsgi.py` (WSGI harness, the `identity_wsgi.py` pattern) + `tests/contract/test_product_catalog_contract.py` (Schemathesis conformance + 34 explicit shape tests). **GREEN 40/40 after the cycle-1 fixes (D-1…D-3, §5 resolved).**
- **7.3** traceability matrix — §1 (all 28 scenarios) + §2 (threat-model mitigations TM-01/02/03); coverage §4.
- **7.4** dependency audits — §6.
- **7.2** real-AWS integration suite — **written and green (5/5)**: `tests/integration/test_product_catalog_dev.py` against the deployed dev environment (§9 below). The m-0015 lesson (moto cannot catch real IAM gaps) is why it exists; it ran after the deploy (9.1/9.2) and the EventHub redeploy (Migration Plan step 0).

## 1. Traceability — all 28 spec-delta scenarios

Unit tests: `services/product-catalog/tests/` (181 tests, §3). Contract tests: `tests/contract/test_product_catalog_contract.py` (explicit shape tests drive the real `product_catalog.router.handler` through the WSGI harness; Schemathesis validates every response against the OpenAPI contract).

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | TMF620/TMF630 conventions | Create and retrieve a product specification | `test_specifications.py::test_create_with_catalog_manager_succeeds`, `::test_get_returns_spec_with_children`; contract `test_product_catalog__create_and_retrieve__returns_201_location_and_reads_back` | PASS |
| 2 | TMF620/TMF630 conventions | Collection retrieval is paginated with totals | `test_specifications.py::test_list_returns_paging_headers`, `::test_list_pagination_is_consistent_with_query`; contract `test_product_catalog__collection_retrieval__paginated_with_totals`; Schemathesis validates `X-Total-Count`/`X-Result-Count` | PASS |
| 3 | TMF620/TMF630 conventions | Partial update via merge-patch | `test_specifications.py::test_patch_content_edit_on_draft_succeeds_no_event`; contract `test_product_catalog__partial_update__merge_patch_changes_only_description` | PASS |
| 4 | TMF620/TMF630 conventions | Reading an unknown specification returns a TMF 404 | `test_specifications.py::test_get_unknown_id_returns_404`; contract `test_product_catalog__reading_unknown__returns_tmf_404`; Schemathesis 404 shape | PASS |
| 5 | TMF620/TMF630 conventions | Invalid creation payload is rejected | `test_specifications.py::test_create_without_name_is_400`, `::test_create_without_body_is_400`; contract `test_product_catalog__invalid_creation_payload__rejected_400_nothing_created` | PASS |
| 6 | TMF620/TMF630 conventions | Collection is filterable by lifecycle state | `test_specifications.py::test_list_filters_by_lifecycle_status`, `::test_list_rejects_invalid_lifecycle_status_filter`, `::test_list_rejects_empty_name_filter` (fix `f7a46dd`); contract `test_product_catalog__collection_filterable__lifecycle_state` | PASS |
| 7 | Versioned product specifications | New version does not mutate the old one | `test_repository.py::test_create_assigns_max_plus_one_within_family`, `::test_create_honours_explicit_version`; `test_specifications.py::test_create_explicit_version_conflict_returns_409`; contract `test_product_catalog__versioning__new_version_does_not_mutate_old` | PASS |
| 8 | Versioned product specifications | Editing an active version in place is refused | `test_specifications.py::test_patch_content_edit_on_active_is_409`; `test_domain.py::test_is_content_edit`; contract `test_product_catalog__editing_active__refused_409_immutable` | PASS |
| 9 | Versioned product specifications | Deleting a referenced specification fails | `test_repository.py::test_delete_referenced_spec_raises_409_and_stays_readable`; `test_specifications.py::test_delete_referenced_is_409_and_still_readable`; contract `test_product_catalog__deleting_referenced__fails_409_still_readable`; **real-AWS** `test_product_catalog_dev.py::test_delete_referenced_spec_fails_409_still_readable` (usage row seeded via an admin DSQL connection, teardown deletes it) | PASS |
| 10 | Versioned product specifications | Deleting an unreferenced draft specification succeeds | `test_repository.py::test_delete_unreferenced_draft_succeeds_then_404`; `test_specifications.py::test_delete_unreferenced_draft_succeeds_then_404`; contract `test_product_catalog__deleting_unreferenced_draft__succeeds_204_then_404` | PASS |
| 11 | Lifecycle changes are published as events | Activation publishes an event | `test_specifications.py::test_patch_transition_publishes_one_event_in_same_transaction`; `test_events.py::test_write_state_change_event_inserts_one_outbox_row`, `::test_publish_state_change_publishes_and_marks_published`; contract `test_product_catalog__activation_publishes_event__one_envelope_same_transaction` (envelope type/source/subject/correlationid/no-orderid + outbox row in the same transaction) | PASS |
| 12 | Lifecycle changes are published as events | A rejected transition publishes no event | `test_specifications.py::test_patch_rejected_transition_publishes_nothing`; contract `test_product_catalog__rejected_transition__publishes_no_event` | PASS |
| 13 | Lifecycle changes are published as events | A registered listener receives the event | `tests/integration/test_product_catalog_dev.py::test_event_leg_listener_receives_activation_event` (real dev AWS; listener `component=product-catalog`; exactly one envelope, subject = version id, correlationid = request's, `lifecycleStatus=active`, orderid absent). Catalog-side legs also proven by #11. | PASS |
| 14 | Lifecycle transitions are enforced | Valid lifecycle progression | `test_domain.py::test_allowed_transitions_succeed`; `test_specifications.py::test_patch_active_to_retired_is_allowed`; contract `test_product_catalog__lifecycle_progression__valid_transitions_succeed` | PASS |
| 15 | Lifecycle transitions are enforced | Invalid transition is rejected | `test_domain.py::test_disallowed_transitions_raise_409_naming_current_and_target`; contract `test_product_catalog__invalid_transition__rejected_409_state_unchanged` | PASS |
| 16 | Lifecycle transitions are enforced | Moving backwards is rejected | `test_specifications.py::test_patch_backwards_transition_is_409`; contract `test_product_catalog__backwards_transition__rejected_409` | PASS |
| 17 | Lifecycle transitions are enforced | A retired version cannot be reactivated | `test_domain.py::test_retired_is_terminal`; `test_specifications.py::test_patch_retired_is_terminal`; contract `test_product_catalog__retired_terminal__cannot_reactivate` | PASS |
| 18 | Characteristic definitions are typed and validated | A constrained characteristic is stored and readable | `test_repository.py::test_create_inserts_characteristics_and_links`; contract `test_product_catalog__characteristics__constrained_stored_readable` | PASS |
| 19 | Characteristic definitions are typed and validated | An unsupported value type is rejected | `test_domain.py::test_unsupported_value_type_rejected_naming_characteristic`; `test_specifications.py::test_create_rejects_invalid_characteristic_naming_it`; contract `test_product_catalog__characteristics__unsupported_value_type_400_naming` | PASS |
| 20 | Characteristic definitions are typed and validated | A contradictory range is rejected | `test_domain.py::test_min_value_greater_than_max_value_rejected`, `::test_min_greater_than_max_cardinality_rejected`; contract `test_product_catalog__characteristics__contradictory_range_400_naming` | PASS |
| 21 | Link to service specifications | Linking to a service specification | `test_specifications.py::test_service_link_adds_link_and_returns_updated_spec`; `test_domain.py::test_valid_link_passes`; contract `test_product_catalog__service_link__links_and_readable` | PASS |
| 22 | Link to service specifications | Linking without a reference fails | `test_specifications.py::test_service_link_empty_reference_is_400`; `test_domain.py::test_empty_link_reference_rejected`, `::test_missing_link_reference_rejected`; contract `test_product_catalog__service_link__empty_reference_400` | PASS |
| 23 | Link to service specifications | Linking with an unknown role fails | `test_specifications.py::test_service_link_unknown_role_is_400`; `test_domain.py::test_unknown_role_rejected`; contract `test_product_catalog__service_link__unknown_role_400` | PASS |
| 24 | Mutations require the catalog-manager role | A caller without the role is forbidden | `test_specifications.py::test_create_cedar_deny_returns_403_nothing_changed`, `::test_patch_requires_cedar`, `::test_delete_requires_cedar`; contract `test_product_catalog__authorization__caller_without_role_forbidden_403` (scripted Cedar deny) | PASS |
| 25 | Mutations require the catalog-manager role | A caller without a token is unauthorized | `test_router.py::test_missing_token_returns_401_tmf_error`; contract `test_product_catalog__authorization__missing_token_401` | PASS |
| 26 | Mutations require the catalog-manager role | A catalog manager is authorized | `test_specifications.py::test_create_with_catalog_manager_succeeds`; contract `test_product_catalog__authorization__catalog_manager_authorized_201` | PASS |
| 27 | Duplicate creation requests | Re-submission with the same key returns the original result | `test_specifications.py::test_create_duplicate_key_returns_original_result`, `::test_create_without_idempotency_key_returns_400`; contract `test_product_catalog__idempotency__same_key_returns_original_result`, `::test_product_catalog__idempotency__missing_key_on_create_400`, `::test_product_catalog__idempotency__missing_key_on_service_link_400` | PASS |
| 28 | Duplicate creation requests | Different keys create separate specifications | `test_specifications.py::test_create_different_keys_create_separate_specifications`; contract `test_product_catalog__idempotency__different_keys_create_separate` | PASS |

**28/28 PASS · 0 pending.**

## 2. Threat-model mitigations

| Mitigation | Test(s) | Result |
|---|---|---|
| **TM-01** merge-patch mutable-field allowlist (unknown/immutable keys → 400 naming the key in every state, checked before the state 409s; create payload closed) | `test_specifications.py::test_patch_unknown_key_is_400_on_draft_and_active_never_409`, `::test_create_rejects_unknown_key_naming_it`, `::test_patch_null_value_is_400`; `test_domain.py::test_mutable_fields_allowlist`, `::test_immutable_after_creation_fields`, `::test_content_fields_exclude_lifecycle_status`; contract `test_product_catalog__merge_patch_allowlist__unknown_key_400_draft_and_active` (`{familyName}`/`{version}` → 400 on draft **and** active, never 409, never applied; `lifecycleStatus` on create → 400); Schemathesis exercises `additionalProperties: false` on both closed schemas | PASS |
| **TM-02** publish-binding Cedar policy (dedicated M2M client bound to `product-catalog`) | **Deploy-stage verification (task 9.2)** — real-Cedar proof (publish as `urn:galaxy:product-catalog` accepted; any other source → 403). Not verifiable in the moto harness (the m-0015 lesson); the CDK policy text is asserted by the infra jest stack tests (task 6.1). | PENDING (deploy) |
| **TM-03** `X-Correlation-Id` bounded at 128 | `test_router.py::test_correlation_id_longer_than_128_returns_400`, `::test_correlation_id_at_the_bound_is_accepted`; contract `test_product_catalog__correlation_id__longer_than_128_400` | PASS — but see **D-1**: the contract does not document the 400 on the two item operations where Schemathesis proved it is reachable |

## 3. Suites

| Suite | Command | Passed | Failed | Skipped | Notes |
|---|---|---|---|---|---|
| product-catalog unit | `uv run pytest services/product-catalog/tests -q --cov=product_catalog` | **189** | 0 | 0 | 181 + 8 fix tests (`f7a46dd`); 1 Powertools idempotency warning (benign) |
| py-common unit (regression) | `uv run pytest packages/py-common/tests -q --cov=galaxy_common` | **160** | 0 | 0 | unchanged package |
| contract | `uv run --with schemathesis pytest tests/contract -q` | **91** | **0** | 0 | health 1, identity 21, event-hub 25, envelope-drift 4, product-catalog 40 — all green after the cycle-1 fixes; deterministic (two identical runs) |
| integration (pre-deploy) | `uv run pytest tests/integration -q` | 0 | 0 | **17** | cloud-marked, skipped cleanly pre-9.1 |
| OpenSpec validation | `npx openspec validate add-product-catalog --strict` | valid | — | — | |
| lint (new test files) | `uv run ruff check tests/contract/product_catalog_wsgi.py tests/contract/test_product_catalog_contract.py` | clean | — | — | `ruff format` applied. (The pre-existing lint findings in the other `tests/contract/` harnesses were fixed by `1e9dfe9` for event-hub; any remainder is outside this change's scope and outside the repo's lint gate, which scans component workspaces.) |

**Observation (not a defect of this change):** a bare `uv run pytest` from the repository root fails collection (60 errors) because pytest recurses into stale `infra/cdk.out/asset.*` CDK bundles (Linux-built `cryptography` wheels). The documented convention (archived test reports) is per-workspace runs, which this report follows. Board red-flag posted for a `testpaths`/`norecursedirs` config or a `cdk.out` cleanup.

## 4. Coverage (threshold: 80% lines on changed packages)

| Package | Lines % | Notes |
|---|---|---|
| `product_catalog` (changed) | **96%** | every module ≥ 94% (`domain` 100%, `config` 100%, `repository` 97%, `m2m` 98%, `specifications` 95%, `deps` 95%, `router` 94%, `events` 94%) |
| `galaxy_common` (unchanged, regression) | 92% | |

## 5. Defects

All three were **minor** contract-conformance findings surfaced by the Schemathesis conformance suite (deterministic, reproduced by hand). None was a security hole; all were request-validation/contract-documentation gaps. Test-engineer did not fix any (tests-only scope); all three were fixed by their owners and **verified resolved on re-test** (see the Re-test section above).

| Id | Severity | Scenario / check | Repro | Expected | Observed | Suspected file | Owner | Status |
|---|---|---|---|---|---|---|---|---|
| D-1 | minor | TM-03 boundary vs contract (ST103 on `GET /productSpecification/{id}` and `DELETE /productSpecification/{id}`) | `GET`/`DELETE` `/tmf-api/productCatalogManagement/v5/productSpecification/<uuid>` with `X-Correlation-Id` of 129 chars (e.g. `curl -H 'X-Correlation-Id: x…129' <url>`); harness: `call("GET", item_path, headers={"X-Correlation-Id": "x"*129})` | the router's TM-03 bound applies to **every** route (design §4: rejected before dispatch), so the contract must document `400` on these two operations as it does on the other four | 400 `InvalidInput` ("X-Correlation-Id exceeds the 128-character bound") — an **undocumented** status for GET item (documented: 200/401/404/500/503) and DELETE item (documented: 204/401/403/404/409/500/503) | `contracts/openapi/product-catalog.yaml` (add the `400` response to the two item operations; the `BadRequest` description already lists the correlation-id bound as a 400 cause) | technical-designer | **RESOLVED** — `db29ded` documents the `400` on both operations; the two conformance cases pass |
| D-2 | minor | Collection filter (ST201 on `GET /productSpecification`) | `GET /tmf-api/productCatalogManagement/v5/productSpecification?name=` (empty `name`, violating the contract's `NameFilter minLength: 1`) | 400 `InvalidInput` — a schema-violating filter must be rejected (the `lifecycleStatus` filter already is) | **200** — the handler treated an empty `name` as "no filter" (`specifications.py::list_specifications` passed `request.query.get("name")` through; `""` is falsy) | `services/product-catalog/src/product_catalog/specifications.py` (`list_specifications`: reject an empty `name` filter value with 400, mirroring the `lifecycleStatus` enum check) | backend-developer | **RESOLVED** — `f7a46dd` rejects the empty filter with 400; unit tests `test_list_rejects_empty_name_filter` / `test_list_non_empty_name_filter_still_works`; conformance case passes |
| D-3 | minor | Service-link reference shape (ST201 on `POST /productSpecification` and `POST /productSpecification/{id}/serviceLink`) | `POST …/productSpecification/<uuid>/serviceLink` with `{"serviceSpecification": {"@type": [], "href": "0"}, "role": "CFS"}` + any `Idempotency-Key` (same class via the create payload's `serviceLinks`) | 400 — the contract types `ServiceSpecificationRef.@type` (and `id`) as `string`; a schema-violating reference must be rejected, like every other closed-payload rule | **200/201** — `domain.validate_service_links` checked only the reference's id/href non-emptiness and the role; `@type`/`id` types were not validated (the offending value was silently dropped by `repository._link_to_params`) | `services/product-catalog/src/product_catalog/domain.py` (`validate_service_links`: reject a present `@type`/`id`/`href` that is not a string) | backend-developer | **RESOLVED** — `f7a46dd` type-validates the reference fields; 6 new unit tests; both conformance cases pass |

**Re-test verdict:** all three fixes verified — contract suite 91/91 (product-catalog 40/40), unit suite 189 @ 96%, no regressions.

## 6. Dependency audits (task 7.4, AGENTS.md §8.6)

- **pip-audit** (`uv run --with pip-audit pip-audit`): **No known vulnerabilities.** Skipped: `galaxy-common`, `galaxy-event-hub`, `galaxy-health`, `galaxy-identity-access`, `galaxy-product-catalog`, `galaxy-sample-handler` — local workspace packages, not on PyPI (expected; same as the event-hub precedent).
- **npm audit** (full): 22 vulnerabilities (1 low, 18 moderate, 3 high) — **all pre-existing, dev/build-tooling only, nothing ships** (`npm audit --omit=dev`: **0 vulnerabilities**):
  - 3 high: `@fission-ai/openspec@2.3.0` (pinned by AGENTS.md §3) → `skills@1.9.0` → `tar` chain. `npm audit fix --force` would install `@fission-ai/openspec@2.0.0`, a **breaking downgrade** of the pinned CLI.
  - 18 moderate: `jest`/`glob`/`minimatch` chain via jest dev dependencies.
  - 1 low: `aws-cdk-lib` ≥ 2.278.0 (infra build-time tooling; the deployed system is the synthesized template).
  - **Justification (identity-access precedent):** none of these ship in the deployed system; the openspec pin is a project decision. Recorded, not blocking. Recommend a separate change to re-pin openspec/aws-cdk-lib when fixed releases exist.

## 7. Agent evals

N/A — no agents, MCP tools or durable workflows in this change (proposal scope; design › Workflows/MCP/agents/UI are all N/A). The contract doubles as the future `catalog-design` agent's tool surface (seam recorded, T-19).

## 8. Pending items (not defects)

1. ~~Task 7.2~~ — **done**, see §9.
2. **TM-02 real-Cedar proof** — deploy stage (task 9.2).
3. ~~**D-1…D-3 fixes**~~ — **done and verified** (`db29ded`, `f7a46dd`; re-test above).
## 9. Task 7.2 — real-AWS integration suite (dev, us-east-2)

Run: 2026-12-06 · `GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit uv run pytest tests/integration/test_product_catalog_dev.py -v -m cloud` → **5 passed, 0 failed in 22 s**.

| # | Check | Test | Result |
|---|---|---|---|
| 1 | Lifecycle draft→test→active with real Cognito tokens (`galaxy-admin`); `galaxy-pm` mutation → 403 | `test_full_lifecycle_with_real_tokens_and_pm_403` | PASS |
| 2 | `Idempotency-Key` duplicate → original result, one specification | `test_create_with_idempotency_key_duplicate_returns_original` | PASS |
| 3 | Seeded `product_spec_usage` row → DELETE 409, spec still readable; seeded rows removed | `test_delete_referenced_spec_fails_409_still_readable` | PASS |
| 4 | Event leg: registered listener receives exactly one `ProductSpecificationStateChangeEvent` (subject, correlationid, `lifecycleStatus=active`, no orderid) | `test_event_leg_listener_receives_activation_event` | PASS |
| 5 | Unauthenticated call → TMF 401 | `test_unauthenticated_catalog_call_is_tmf_401` | PASS |

**Finding (m-0082, non-blocking, owner event-hub):** the listener is registered with `component=product-catalog`, not `eventType=…`. In one earlier run an `eventType` (detail-type-suffix) rule matched the rule-activation probe but missed the real event published 0.44 s later, while a source-prefix rule on the same bus received it. Single observation, possibly free-plan EventBridge eventual consistency, but the failure is silent. The suite asserts the delivered envelope's type and payload, so the scenario is still proven. A rule-activation probe (rules take 3–12 min to activate) makes the leg deterministic.

**Teardown:** the suite deletes its hub registrations and seeded DSQL rows. Event-hub unsubscribe leaves the EventBridge rule DISABLED rather than deleting it, so four disabled `galaxy-eventhub-catalog-it-*` rules had accumulated from this and earlier stalled runs. I removed them manually (targets and rules); no `catalog-it` queues, rules or seeded rows remain. Secrets are read from Secrets Manager at run time, with none hard-coded.

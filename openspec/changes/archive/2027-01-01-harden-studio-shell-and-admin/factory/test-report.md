# Test report: harden-studio-shell-and-admin

Verdict: PASS
Validation receipt: e0954ba5-bb89-49d9-8de6-93b7a20c2e30:1
Implementation digest: b3474a476954f5e6ea1e8515930bc739821207504c8cb4beb4c5d4cbdb2c58e5
Run: 2027-01-01T20:15:24Z · 9d5920ba (branch `change/harden-studio-shell-and-admin`; merge of 0df9309b with origin/main 61ba630d; merge-base HEAD origin/main = 61ba630d)

Merged-checkout re-run 2 (run `d54ab2df-ae69-49f2-8b5d-1249a1ad4301`, attempt 1);
the prior re-test was run `0eb9322c-abb1-4802-8e07-535758e70814` at `807656bb`.
This report re-issues the test receipt after origin/main moved to `61ba630d`
(a docs/roadmap-only commit) and merged into the change branch as `9d5920ba`
on top of `0df9309b`; the only delta since the prior re-test is
`docs/roadmap/consolidate-requirements-and-close-stakeholder-gaps.md` (one
line). Product code, the four test files, contracts, services, simulators,
agents, packages, infra, seed and Studio docs are unchanged; no test file,
production code or doc edit was needed in this re-test. The evidence digest at
this HEAD is
`b3474a476954f5e6ea1e8515930bc739821207504c8cb4beb4c5d4cbdb2c58e5`
(matching the assignment digest), verified identical immediately before and
after the suites with `evidence digest` (the digest source for `evidence
check`; `evidence check` and `validation check` shell commands remain denied by
the test-engineer role's shell permission policy in this checkout, so the
validation receipt is echoed from the assignment). Validation receipt
`e0954ba5-bb89-49d9-8de6-93b7a20c2e30:1` was re-checked as the assigned value.
Digest progression: `e42ecded…` (9ec87ce1) → `9dcf30bd…` (807656bb, after the
TH-1/TH-2 test-only fixes committed in `5ef9632d`) → `b3474a47…` (9d5920ba,
docs/roadmap-only merge). Test files: `tests/contract/test_studio_shell_and_admin.py`
(10 tests), `tests/integration/test_studio_shell_and_admin.py` (9 tests),
`tests/security/test_studio_shell_and_admin.py` (15 tests),
`tests/e2e/studio-shell-and-admin.spec.ts` (3 gated tests, clean skip when the
gate env is unset). No production code, docs, contracts, services or
`tests/security/test_plan_item_sites.py` were edited in this re-test; the
report is the only changed file (allowed write).

## Traceability

Module legend for the Test(s) column:

- `C-RD` = `apps/studio/src/test/roleDefinitionsScreen.test.tsx`
- `C-MR` = `apps/studio/src/test/modelRegistryScreen.test.tsx`
- `C-AT` = `apps/studio/src/test/auditTrailScreen.test.tsx`
- `C-NAV` = `apps/studio/src/test/adminNavigation.test.tsx`
- `C-A11Y` = `apps/studio/src/test/adminAccessibility.test.tsx`
- `C-DLG` = `apps/studio/src/test/modelRegistryDialogs.test.tsx`
- `C-CMD` = `apps/studio/src/test/adminCommands.test.ts`
- `C-ADM` = `apps/studio/src/test/adminCommon.test.ts`
- `C-CFG` = `apps/studio/src/test/modelRegistryRuntimeConfig.test.ts`
- `C-SES` = `apps/studio/src/test/sessionCache.test.tsx`
- `C-PRX` = `apps/studio/src/test/modelRegistryProxy.test.ts`
- `C-NAVSRC` = `apps/studio/src/lib/navigation.test.ts`
- `CT` = `tests/contract/test_studio_shell_and_admin.py`
- `IT` = `tests/integration/test_studio_shell_and_admin.py`
- `SEC` = `tests/security/test_studio_shell_and_admin.py`
- `E2E` = `tests/e2e/studio-shell-and-admin.spec.ts` (skipped cleanly this run:
  `GALAXY_STUDIO_BASE_URL`/`GALAXY_E2E_USERNAME`/`GALAXY_E2E_PASSWORD` unset)
- `SEED` = `infra/lambda/seed/tests/test_seed.py`
- `INF` = `infra/test/web-hosting-stack.test.ts`

All component tests below passed in the Studio run (33 files, 766 tests). All
`CT`/`IT`/`SEC` tests passed (34 tests). `SEED` (21) and `INF` (22) passed. The
e2e rows list the e2e test as gated (clean skip, env condition recorded) and a
non-e2e passing test for every scenario, so no scenario depends only on the
skipped e2e run.

| Capability | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| studio | Studio shell groups navigation by area and shows admin entries only to permitted roles | An administrator sees every area and the Admin entries | C-NAV::shows Operations then Admin areas with visible labels for an admin holding all nine entries; C-NAVSRC::shows an admin all nine entries; E2E gated::galaxy-admin sees both areas and all nine entries | PASS |
| studio | Studio shell groups navigation by area and shows admin entries only to permitted roles | A catalog manager sees no admin-only entry | C-NAV::shows a catalogManager only Reference data and Users and groups; E2E gated::a catalog manager sees only Reference data and Users and groups | PASS |
| studio | Studio shell groups navigation by area and shows admin entries only to permitted roles | An order-operations user sees the operations entries and no admin-only entry | C-NAV::shows an orderOperations user Reference data, Users and groups, Orders, Umbrella orders and Fallout | PASS |
| studio | Studio shell groups navigation by area and shows admin entries only to permitted roles | An event operator sees the Dead letter entry and no admin-only entry | C-NAV::shows an eventOperator Reference data, Users and groups and Dead letter | PASS |
| studio | Studio shell groups navigation by area and shows admin entries only to permitted roles | Every admin screen opens from its own address | C-NAV::opens %s directly into its screen for an admin (it.each ADMIN_ROUTES); E2E gated::admin demo story opens the three screens from their addresses | PASS |
| studio | Admin screens are usable only by platform admins | A non-admin is refused with no admin reads | C-RD::renders the delivered access-refused naming admin with zero requests when the caller lacks the admin role; C-MR::refuses a non-admin caller naming admin and issues zero requests; C-AT::renders the delivered access-refused naming admin with zero requests when the caller lacks the admin role; C-NAV::renders AccessRefused naming admin at %s with zero admin requests; C-A11Y gate-miss tests; SEC::test_studio_security__server__non_admin_refused_403_with_no_change_and_no_data; E2E gated::catalog manager refusal | PASS |
| studio | Admin screens are usable only by platform admins | A platform refusal renders as access refused with reason and correlation id | C-RD::renders access refused with the server reason and correlation id on a 403 read and clears the admin cache; C-MR::renders access refused with the server reason and correlation id on a 403 profile read and clears the admin cache; C-MR::renders the screen-level access refused when the bindings read is refused with 403; C-AT::renders a screen-level access refused with the server reason and correlation id when the platform read is 403 and clears the admin cache; C-A11Y 403 refusal axe tests; SEC::test_studio_security__server__non_admin_refused_403_with_no_change_and_no_data | PASS |
| studio | Admin screens are usable only by platform admins | An access change takes effect with a new access token | IT::test_studio_admin__access__non_admin_refused_with_no_data_and_new_token_flips_decision; SEC::test_studio_security__server__non_admin_refused_403_with_no_change_and_no_data; E2E gated::a role granted or removed with a new access token flips access on /admin/roles | PASS |
| studio | Admin screens show loading, empty and retryable failure states | A screen shows a loading state while its read is pending | C-RD::shows the loading state while the role read is pending and no role row; C-MR::shows the loading state in each section while its read is pending and no row; C-AT::shows both loading states and no audit row while the reads are pending; C-A11Y loading axe tests; C-NAV::renders the RouteLoading pending skeleton with role=status and three Skeleton bars | PASS |
| studio | Admin screens show loading, empty and retryable failure states | An empty role collection shows the empty state | C-RD::shows the empty state with the New role action when no role exists; C-A11Y::is axe-clean with the empty state and its next action | PASS |
| studio | Admin screens show loading, empty and retryable failure states | A read failure renders a retryable error with its correlation id | C-MR::keeps bindings rows and retries only the failed profile read on a 503; C-RD::renders a retryable error with the server correlation id and a retry that lists the roles; C-AT::renders a retryable error with the server correlation id for a platform read failure and keeps the registry rows; C-A11Y read-error axe tests | PASS |
| studio | Role definitions screen lists, creates and updates roles | Admin sees every role | C-RD::lists admin, customerProjectManager and billingClerk with system-role marking and edit actions; IT::test_studio_admin__role_definitions__created_and_updated_role_persist_on_reread; SEED::test_seed_gives_admin_the_admin_system_role; E2E gated::admin demo story lists admin and customerProjectManager as System role | PASS |
| studio | Role definitions screen lists, creates and updates roles | Admin creates a role | C-RD::creates a role with a name and description, persists it and shows it on re-open; IT::test_studio_admin__role_definitions__created_and_updated_role_persist_on_reread; E2E gated::admin demo story creates billingClerk with one keyed POST | PASS |
| studio | Role definitions screen lists, creates and updates roles | Admin updates a non-system role's name and description | C-RD::updates a non-system role name and description with a merge-patch diff and persists it; IT::test_studio_admin__role_definitions__created_and_updated_role_persist_on_reread | PASS |
| studio | Role definitions screen lists, creates and updates roles | A system role's description changes but its name is not editable | C-RD::shows a system role name read-only with no input control and updates only its description; C-A11Y::is axe-clean with the edit dialog for a system role (name read-only, no input control); IT::test_studio_admin__role_definitions__system_role_name_change_is_refused_and_conflict_leaves_one_role; SEED::test_seed_gives_admin_the_admin_system_role | PASS |
| studio | Role definitions screen lists, creates and updates roles | A refused save shows the reason and leaves the change unapplied | C-RD::shows a 409 refusal with the server reason, message and correlation id and leaves the list unchanged; CT::test_studio_contract__errors__tmf_error_shape_and_correlation_id_header (409 TMF Error shape); IT::test_studio_admin__role_definitions__system_role_name_change_is_refused_and_conflict_leaves_one_role; C-A11Y 409 axe test | PASS |
| studio | Role definitions screen lists, creates and updates roles | A blank role name is rejected before any request | C-RD::rejects a blank role name before any request and moves focus to the name input; C-A11Y::marks the invalid role-name input aria-invalid/aria-describedby, moves focus to it and is axe-clean | PASS |
| studio | Role definitions screen lists, creates and updates roles | A forbidden role save shows the refusal and leaves the list unchanged | C-RD::renders access refused with the server reason and correlation id on a 403 save and clears cached roles; SEC::test_studio_security__server__non_admin_refused_403_with_no_change_and_no_data | PASS |
| studio | Role definitions screen lists, creates and updates roles | A failed save shows an error state with its correlation id and a retry | C-RD::keeps the entered values on a 503 save and retries with the same Idempotency-Key; C-A11Y::is axe-clean with the 503 save error state (role=alert) and its correlation id; CT::test_studio_contract__headers__commands_require_key_and_test_accepts_none | PASS |
| studio | Admin commands carry an idempotency key and apply once | A retried save sends the same idempotency key | C-RD::keeps the entered values on a 503 save and retries with the same Idempotency-Key; C-MR::keeps the entered values on a 503 profile save and retries with the same Idempotency-Key; C-CMD::(a) role create: a 503 keeps the key and Retry re-sends the same POST /role body with that key; success clears the key; CT::test_studio_contract__declarations__idempotency_key_required_on_commands_and_absent_on_test; IT::test_studio_admin__commands__duplicate_submission_with_same_key_applies_once | PASS |
| studio | Admin commands carry an idempotency key and apply once | A duplicate submission with the same key applies once | IT::test_studio_admin__commands__duplicate_submission_with_same_key_applies_once; C-CMD::(a) a duplicate submission with the same key re-sends that key and returns the original result; CT::test_studio_contract__headers__commands_require_key_and_test_accepts_none | PASS |
| studio | Admin commands carry an idempotency key and apply once | The connectivity test sends no idempotency key | C-MR::runs the connectivity test with no Idempotency-Key and shows healthy with the test time; C-CFG::sends the connectivity test with no Idempotency-Key and no body; C-CMD::(e) the connectivity test POST /modelProfile/{id}/test carries no Idempotency-Key property and no body; CT::test_studio_contract__declarations__idempotency_key_required_on_commands_and_absent_on_test; CT::test_studio_contract__headers__commands_require_key_and_test_accepts_none; SEC::test_studio_security__source__no_storage_or_logging_of_tokens_claims_or_keys; E2E gated::connectivity call asserts no idempotency key and no body | PASS |
| studio | Model registry screen lists profiles and agent bindings without credentials | Admin sees the profiles and their bindings | C-MR::lists every profile field and binding with the secret reference as text and no credential control; IT::test_studio_admin__model_registry__profile_create_edit_state_test_binding_persist_on_reread; E2E gated::admin demo story lists fast and the order-intake binding | PASS |
| studio | Model registry screen lists profiles and agent bindings without credentials | The screen shows the secret reference and never a credential value | C-MR::lists every profile field and binding with the secret reference as text and no credential control; C-DLG::offers no credential or password field and renders the secret reference as a plain text input with help text; SEC::test_studio_security__server__no_credential_value_in_responses_audit_events_or_logs; SEC::test_studio_security__source__no_credential_field_or_embedded_credential | PASS |
| studio | Model registry screen lists profiles and agent bindings without credentials | The profile form offers the existing profiles as fallback choices | C-MR::offers existing profiles plus No fallback and sets the chosen fallback with no typing; C-DLG::fallback select lists existing profiles plus No fallback and excludes the profile being edited | PASS |
| studio | Model registry screen creates and edits model profiles | Admin creates a model profile | C-MR::creates a profile through the dialog, persists it and shows it on re-open; IT::test_studio_admin__model_registry__profile_create_edit_state_test_binding_persist_on_reread | PASS |
| studio | Model registry screen creates and edits model profiles | Admin edits a profile's model identifier and secret reference | C-MR::edits a profile model identifier and secret reference with a minimal merge-patch and leaves other fields unchanged; IT::test_studio_admin__model_registry__profile_create_edit_state_test_binding_persist_on_reread | PASS |
| studio | Model registry screen creates and edits model profiles | A profile's name and state are not editable in the profile form | C-DLG::edit mode shows the profile name read-only with no input control; C-A11Y::is axe-clean with the profile form dialog open (create and edit); SEC::test_studio_security__source__role_profile_and_binding_form_invariants; CT::test_studio_contract__request_bodies__validate_against_contract_schemas | PASS |
| studio | Model registry screen creates and edits model profiles | A profile with a missing base URL is refused naming the field | C-MR::renders a 400 naming baseUrl verbatim and leaves the profiles list unchanged; CT::test_studio_contract__request_bodies__validate_against_contract_schemas (ModelProfileCreate requires baseUrl); IT::test_studio_admin__model_registry__profile_create_edit_state_test_binding_persist_on_reread | PASS |
| studio | Model registry screen creates and edits model profiles | A duplicate profile name is refused and leaves the list unchanged | C-MR::shows a 409 duplicate-name refusal verbatim and leaves exactly one profile with that name; IT::test_studio_admin__commands__duplicate_submission_with_same_key_applies_once; CT::test_studio_contract__errors__tmf_error_shape_and_correlation_id_header | PASS |
| studio | Model registry screen creates and edits model profiles | A fallback cycle is refused with the reason the platform reports | C-MR::renders the platform fallback-cycle 400 verbatim and leaves the profile fallback unchanged; CT::test_studio_contract__request_bodies__validate_against_contract_schemas | PASS |
| studio | Model registry screen creates and edits model profiles | A failed profile save keeps the entered values and retries | C-MR::keeps the entered values on a 503 profile save and retries with the same Idempotency-Key; C-A11Y::renders a profile form 503 error state (role=alert) with its correlation id, axe-clean; C-DLG::a 503 profile save renders an error state with its correlation id and Retry re-sends the same body with the same key | PASS |
| studio | Model registry screen activates and deactivates profiles with confirmation | A confirmed deactivation shows the inactive state | C-MR::deactivates a profile after confirmation, shows inactive and offers activation only, and re-open shows inactive; C-A11Y::operates the deactivate confirmation by keyboard (Enter opens, Enter confirms); IT::test_studio_admin__model_registry__profile_create_edit_state_test_binding_persist_on_reread | PASS |
| studio | Model registry screen activates and deactivates profiles with confirmation | Dismissing the confirmation sends no state change | C-MR::sends no state change when the confirmation is dismissed by Cancel or Escape; C-A11Y::dismisses the confirmation with Escape, sends nothing and returns focus to its trigger; C-CMD::(f) closing the binding dialog without saving sends no request | PASS |
| studio | Model registry screen activates and deactivates profiles with confirmation | A profile already inactive is reported and its state refreshes | C-MR::reports an already-inactive conflict with the server reason and correlation id and refreshes the profile to inactive; IT::test_studio_admin__model_registry__profile_create_edit_state_test_binding_persist_on_reread; C-A11Y::renders a state-change 409 refusal banner (role=alert), axe-clean | PASS |
| studio | Model registry screen activates and deactivates profiles with confirmation | A forbidden state change is reported and leaves the state unchanged | C-MR::reports a forbidden state change as access refused with reason and correlation id and leaves the profile active; SEC::test_studio_security__server__non_admin_refused_403_with_no_change_and_no_data; IT::test_studio_admin__access__non_admin_refused_with_no_data_and_new_token_flips_decision | PASS |
| studio | Model registry screen tests a profile's connectivity | A healthy profile reports healthy | C-MR::runs the connectivity test with no Idempotency-Key and shows healthy with the test time; IT::test_studio_admin__model_registry__profile_create_edit_state_test_binding_persist_on_reread; C-A11Y::renders a healthy connectivity result in an aria-live=polite region with a labelled badge and icon; E2E gated::connectivity test shows healthy | PASS |
| studio | Model registry screen tests a profile's connectivity | An unhealthy profile reports the platform's reason | C-MR::shows an unhealthy connectivity result with the platform reason and keeps the configuration unchanged; C-A11Y::renders an unhealthy connectivity result with the platform reason and a labelled badge and icon; IT::test_studio_admin__model_registry__profile_create_edit_state_test_binding_persist_on_reread | PASS |
| studio | Model registry screen tests a profile's connectivity | A refused test shows the reason and correlation id | C-MR::shows access refused with reason and correlation id and no result status when the connectivity test is refused; SEC::test_studio_security__server__non_admin_refused_403_with_no_change_and_no_data; C-A11Y::renders a connectivity 400 refusal banner (role=alert) and no result status, axe-clean | PASS |
| studio | Model registry screen tests a profile's connectivity | A failed test renders a retryable error with its correlation id | C-MR::shows a retryable connectivity error with its correlation id and retries the same test without an idempotency key; C-A11Y::renders a connectivity 503 error state (role=alert) with its correlation id, axe-clean | PASS |
| studio | Model registry screen binds and rebinds agents to profiles | Admin rebinds an agent to another profile | C-MR::rebinds an agent to an active profile with exactly one keyed request and shows the new binding on re-open; C-DLG::rebind shows the agent read-only, lists only active profiles and sends one PATCH { profileName } with a key; IT::test_studio_admin__model_registry__rebind_visible_to_next_resolution_with_no_deploy; E2E gated::admin demo story swaps order-intake to fast with one keyed PATCH | PASS |
| studio | Model registry screen binds and rebinds agents to profiles | The profile choice lists only active profiles | C-DLG::rebind shows the agent read-only, lists only active profiles and sends one PATCH { profileName } with a key; SEC::test_studio_security__source__role_profile_and_binding_form_invariants; C-A11Y::is axe-clean with the rebind dialog open (agent read-only) and the no-active-profile hint | PASS |
| studio | Model registry screen binds and rebinds agents to profiles | Closing the rebind form without saving sends no change | C-MR::sends no binding change when the rebind dialog is closed without saving; C-DLG::closing the rebind form without saving sends no binding change; C-CMD::(f) closing the binding dialog without saving sends no request | PASS |
| studio | Model registry screen binds and rebinds agents to profiles | Rebinding to a profile the platform reports missing is refused | C-MR::renders the platform 400 for a missing profile verbatim and keeps the binding unchanged; C-DLG::a missing-profile 400 on rebind renders the server refusal verbatim and keeps the dialog open; IT::test_studio_admin__commands__duplicate_submission_with_same_key_applies_once | PASS |
| studio | Model registry screen binds and rebinds agents to profiles | Admin binds an unbound agent | C-MR::binds an unbound agent to an active profile and shows it on re-open; C-DLG::bind shows an agent input and sends one POST /agentModelBinding with the trimmed agent and profileName; IT::test_studio_admin__model_registry__profile_create_edit_state_test_binding_persist_on_reread | PASS |
| studio | Model registry screen binds and rebinds agents to profiles | A binding for an already-bound agent is refused | C-MR::shows a 409 already-bound refusal verbatim and keeps one binding for the agent; C-A11Y::renders an agent-binding 409 refusal banner (role=alert), axe-clean; IT::test_studio_admin__commands__duplicate_submission_with_same_key_applies_once | PASS |
| studio | Model registry screen binds and rebinds agents to profiles | A forbidden rebind leaves the binding unchanged | C-MR::reports a forbidden rebind as access refused with reason and correlation id and leaves the binding unchanged; SEC::test_studio_security__server__non_admin_refused_403_with_no_change_and_no_data; IT::test_studio_admin__access__non_admin_refused_with_no_data_and_new_token_flips_decision | PASS |
| studio | Model registry screen binds and rebinds agents to profiles | A rebind from the screen takes effect with no deploy | IT::test_studio_admin__model_registry__rebind_visible_to_next_resolution_with_no_deploy (next resolution returns fast's configuration; AgentModelBindingChangeEvent previous/new); IT::test_studio_admin__commands__write_audit_entries_with_changed_fields_and_announce_unchanged_event_shape; E2E gated::rebind visible in the Audit trail old → new | PASS |
| studio | Audit trail screen lists and filters platform audit entries | Admin sees the platform audit entries newest first | C-AT::lists platform audit entries newest first with actor, action, target, outcome, timestamp and correlation id; IT::test_studio_admin__audit__filters_narrow_the_read; E2E gated::platform audit rows newest first (e-2 before e-1) | PASS |
| studio | Audit trail screen lists and filters platform audit entries | Filtering by outcome narrows the list and is passed to the read | C-AT::filtering by outcome narrows the list, is passed to the read, and Clear resets draft and applied filters; CT::test_studio_contract__queries__studio_query_mapping_validates_and_narrows; IT::test_studio_admin__audit__filters_narrow_the_read | PASS |
| studio | Audit trail screen lists and filters platform audit entries | Filtering by actor, action and time window narrows the list | C-AT::sends actor, action and the UTC-converted time window to the read; C-A11Y::submits the audit filters form with Enter and sends the trimmed actor filter; CT::test_studio_contract__queries__studio_query_mapping_validates_and_narrows; IT::test_studio_admin__audit__filters_narrow_the_read | PASS |
| studio | Audit trail screen lists and filters platform audit entries | No matching entry shows the empty state | C-AT::shows the filtered empty-state description when no entry matches the applied filters; C-AT::shows the platform and registry empty states when the collections have no entries; C-A11Y::is axe-clean with both audit lists empty | PASS |
| studio | Audit trail screen lists and filters platform audit entries | Opening an entry shows its full record | C-AT::opens one entry with the detail read, shows its full record, and closes on Escape; IT::test_studio_admin__audit__filters_narrow_the_read (GET /auditEntry/{id}); C-A11Y::opens the audit detail dialog by keyboard, closes it with Escape and returns focus to its trigger | PASS |
| studio | Audit trail screen shows model-registry audit entries with changed fields | A registry audit entry shows the changed fields | C-AT::shows registry audit entries with changed fields old → new and no credential value; IT::test_studio_admin__commands__write_audit_entries_with_changed_fields_and_announce_unchanged_event_shape; E2E gated::registry audit row shows profileName reasoning → fast | PASS |
| studio | Audit trail screen shows model-registry audit entries with changed fields | A profile update entry shows the changed model and no credential value | C-AT::shows registry audit entries with changed fields old → new and no credential value; SEC::test_studio_security__server__no_credential_value_in_responses_audit_events_or_logs; IT::test_studio_admin__commands__write_audit_entries_with_changed_fields_and_announce_unchanged_event_shape | PASS |
| studio | Audit trail screen shows model-registry audit entries with changed fields | A failed registry audit read shows a retryable error and keeps the platform entries | C-AT::renders a retryable error with the server correlation id for a registry read failure and keeps the platform rows; C-A11Y::is axe-clean with a registry read failure isolated to its section (role=alert), keeping the platform rows | PASS |

Mapped scenarios: **56 / 56** (0 unmapped); failing: **0**.

### Review focus (tasks.md) → tests

| Review-focus item | Pinning test(s) | Result |
|---|---|---|
| Hosted Studio before task 4.2 / any admin read returning the SPA `index.html` 200 | C-MR::renders a retryable error and never the HTML fallback or an empty state on a non-JSON 200; C-RD::renders a retryable error and no empty list when the role read returns a non-JSON 200 fallback; C-AT::renders a retryable error state when a read returns the non-JSON 200 SPA fallback; C-ADM::rejects a non-array success as a retryable error naming the interface and the local-proxy path; SEC::test_studio_security__source__no_untrusted_html_constructs | PASS |
| Audit filters: typing issues no read; Apply sends trimmed actor/action/outcome/UTC ISO window omitting empties; Clear resets; unparsable time omitted | C-AT::typing in the filters issues no read and Apply sends trimmed actor/action and the chosen outcome; C-AT::sends actor, action and the UTC-converted time window to the read; C-AT::trims actor/action and omits empty or unparsable filter values from the query; CT::test_studio_contract__queries__studio_query_mapping_validates_and_narrows; IT::test_studio_admin__audit__filters_narrow_the_read | PASS |
| Edit after 503 vs Retry without edit; 400/409 clears key; dismiss sends nothing | C-CMD cases (a)–(j) including (a)/(b)/(c)/(d)/(f); C-RD 503 save same-key retry; C-MR 503 profile/state same-key retry; IT::test_studio_admin__commands__duplicate_submission_with_same_key_applies_once | PASS |
| Sign-out on a shared browser, next user signs in without reload; cache empty; signing-out no admin request | C-SES::clears the query and mutation caches when the session signs out; C-SES::leaves the cache untouched while the session is signed in or loading; C-SES::does not clear the cache on a first mount while loading; SEC::test_studio_security__source__session_cache_reset_clears_on_sign_out | PASS |
| Dev starts without/invalid/valid `GALAXY_MODEL_REGISTRY_PROXY_TARGET`; proxy absent from build; target passes headers | C-PRX 18 tests (unset/blank, http, other host/Region, lookalike, userinfo, path/query/hash, malformed, no raw echo, config load, proxy entry, loopback port, build absent); SEC::test_studio_security__source__dev_proxy_guard_rejects_bad_targets_and_build_has_no_proxy (executes delivered guard via node) | PASS |
| Keyboard user closes an admin dialog; focus returns to trigger; ConfirmDialog parity; `packages/ui-kit` unchanged | C-A11Y 57 tests including ::dismisses the create-role dialog with Escape and returns focus to its trigger, ::dismisses the confirmation with Escape, sends nothing and returns focus to its trigger, ::opens the audit detail dialog by keyboard, closes it with Escape and returns focus to its trigger; C-MR confirmation/keyboard tests; SEC::test_studio_security__files__no_change_outside_declared_scope (packages unchanged) | PASS |

All 6 review-focus items are pinned by passing tests.

## Suites

| Suite | Passed | Failed | Skipped | Duration | Command |
|---|---|---|---|---|---|
| Studio lint | — (exit 0) | 0 | — | ~4s | `npm run lint -w apps/studio` |
| Studio typecheck | — (exit 0) | 0 | — | ~7s | `npm run typecheck -w apps/studio` |
| Studio tests (Vitest, standard) | 766 (33 files) | 0 | 0 | 19.10s | `npm run test -w apps/studio` |
| Studio build | — (exit 0) | 0 | — | 2.79s | `npm run build -w apps/studio` |
| Studio tests with v8 line coverage | 766 (33 files) | 0 | 0 | 64.85s | `npm run test -w apps/studio` equivalent with ephemeral `@vitest/coverage-v8@3.2.7` and `--maxWorkers=1` (see Coverage notes; manifests untouched) |
| Contract tests | 10 | 0 | 0 | 1.55s | `uv run pytest tests/contract/test_studio_shell_and_admin.py -q` |
| Integration tests | 9 | 0 | 0 | 1.87s | `uv run pytest tests/integration/test_studio_shell_and_admin.py -q` |
| Security tests | 15 | 0 | 0 | 1.76s | `uv run pytest tests/security/test_studio_shell_and_admin.py -q` |
| Contract+integration+security together | 34 | 0 | 0 | 13.07s | `uv run pytest tests/contract/test_studio_shell_and_admin.py tests/integration/test_studio_shell_and_admin.py tests/security/test_studio_shell_and_admin.py -q` |
| Dev seed tests | 21 | 0 | 0 | 0.71s | `uv run --directory infra/lambda/seed pytest tests -q` |
| Infra web-hosting stack tests | 22 | 0 | 0 | 6.17s | `npm test --workspace @galaxy/infra -- --runInBand test/web-hosting-stack.test.ts` |
| Playwright e2e (gated) | 0 | 0 | 3 | ~2s | `npx playwright test tests/e2e/studio-shell-and-admin.spec.ts` — clean gated skip because `GALAXY_STUDIO_BASE_URL`, `GALAXY_E2E_USERNAME`, `GALAXY_E2E_PASSWORD` are unset; the spec typechecks and compiles under the Playwright config; re-run with the env set against a running Studio/mocked API |
| Secret scan gate tests | 19 | 0 | 0 | 1.06s | `uv run pytest tests/security/test_secret_scan_gate.py -q` |
| Contract lint (Redocly) | — (exit 0) | 0 | — | ~2s | `npx --yes @redocly/cli lint contracts/openapi/identity-access.yaml contracts/openapi/model-registry.yaml` — 0 errors, 0 warnings |
| OpenSpec validate | — (exit 0) | 0 | — | ~2s | `npx openspec validate harden-studio-shell-and-admin --strict` |
| Python test lint/format (new files) | — (exit 0) | 0 | — | <1s | `uv run ruff check …` and `uv run ruff format --check …` on the three new test modules — all checks passed, 3 files already formatted |
| Infra synth (`cdk-nag`) | — (exit 0) | 0 | — | ~60s | `npm run synth --workspace @galaxy/infra` (preflight, not a deployment); no cdk-nag findings, no new suppression |
| Dependency audit root | — (exit 0) | 0 | — | ~2s | `npm audit --omit=dev` — found 0 vulnerabilities |
| Dependency audit Studio | — (exit 0) | 0 | — | ~2s | `npm audit --omit=dev -w apps/studio` — found 0 vulnerabilities |
| Python dependency audit | — | — | — | — | `uvx pip-audit` SKIP: no Python lockfile changed (`uv.lock`, `pyproject.toml` unchanged — SEC::test_studio_security__files__no_change_outside_declared_scope) |

Re-run of every failing test: no test failed in this re-test; all required
suites are green at `9d5920ba`. Two test-harness assertions failed on the
earlier merged checkout because they were pinned to the pre-merge base
(`9ec87ce1`); both were reproduced and fixed in the test files in the prior
re-test (TH-1, TH-2 under Defects, committed `5ef9632d`), and no test file was
changed here. No required suite has a failing or skipped assertion (other than
the gated e2e skip). One advisory observation (not blocking) is recorded under
Defects.

## Coverage

Measured on the full Studio test run (33 files, 766 tests) with the v8 coverage
provider (`@vitest/coverage-v8@3.2.7`, fetched ephemerally into the npm exec
cache with a temporary out-of-repo Vitest config; **no** `package.json`,
`package-lock.json` or workspace manifest change — confirmed by the file-list
assertion in `SEC::test_studio_security__files__no_change_outside_declared_scope`
and by re-running `npm run test -w apps/studio` unchanged). `--maxWorkers=1`
was used for the coverage measurement (see OBS-1 advisory note). Re-measured on
this HEAD (`9d5920ba`): 33 files / 766 tests passed in 64.85s,
`apps/studio` 93.26% lines (7930 / 8503); apps/studio and its tests are
unchanged since the prior re-test, so the per-file figures above are identical.

Package result: **`apps/studio` 93.26% lines (7930 / 8503)** — threshold ≥ 80%
met. Every changed source file is ≥ 80%:

| File (changed by this change) | Lines % | Lines | Notes |
|---|---|---|---|
| `apps/studio/src/App.tsx` | 100 | 60/60 | `SessionCacheReset` render + `modelRegistryApiBaseUrl` wiring |
| `apps/studio/src/router.tsx` | 100 | 109/109 | lazy admin routes |
| `apps/studio/src/lib/navigation.ts` | 100 | 27/27 | new single source of truth |
| `apps/studio/src/lib/roles.ts` | 83.87 | 26/31 | `ADMIN_ROLES` added; lower lines are delivered role helpers (`groupsOf` etc.) |
| `apps/studio/src/lib/api/clients.tsx` | 94.59 | 70/74 | model-registry client + authFetch |
| `apps/studio/src/lib/auth/config.ts` | 100 | 26/26 | `VITE_MODEL_REGISTRY_API_BASE_URL` |
| `apps/studio/src/lib/auth/SessionCacheReset.tsx` | 100 | 11/11 | new |
| `apps/studio/src/lib/a11y/useDialogFocusReturn.ts` | 100 | 10/10 | new (A11Y-1) |
| `apps/studio/src/routes/RootLayout.tsx` | 98.73 | 78/79 | grouped nav |
| `apps/studio/src/routes/RouteLoading.tsx` | 100 | 13/13 | new |
| `apps/studio/src/components/AdminScreenFrame.tsx` | 100 | 10/10 | new |
| `apps/studio/src/components/RefusalBanner.tsx` | 100 | 19/19 | new |
| `apps/studio/src/components/ConfirmDialog.tsx` | 94.44 | 68/72 | new; uncovered lines are defensive branch lines in the close/error path |
| `apps/studio/src/features/admin-common/adminCommand.ts` | 100 | 8/8 | new |
| `apps/studio/src/features/admin-common/adminQueryKeys.ts` | 100 | 17/17 | new |
| `apps/studio/src/features/admin-common/adminResponse.ts` | 100 | 21/21 | new |
| `apps/studio/src/features/admin-common/adminState.ts` | 100 | 13/13 | new |
| `apps/studio/src/features/role-definitions/RoleDefinitionsScreen.tsx` | 100 | 147/147 | new |
| `apps/studio/src/features/role-definitions/RoleFormDialog.tsx` | 96.65 | 231/239 | error-path branches partly covered via component tests |
| `apps/studio/src/features/role-definitions/roleDefinitionsQueries.ts` | 84.21 | 64/76 | mutation network-error branch lines |
| `apps/studio/src/features/model-registry/ModelRegistryScreen.tsx` | 99.08 | 544/549 | new |
| `apps/studio/src/features/model-registry/ModelProfileFormDialog.tsx` | 94.75 | 361/381 | error-path branches |
| `apps/studio/src/features/model-registry/AgentBindingDialog.tsx` | 94.57 | 209/221 | error-path branches |
| `apps/studio/src/features/model-registry/modelRegistryFormat.ts` | 100 | 37/37 | new |
| `apps/studio/src/features/model-registry/modelRegistryQueries.ts` | 84.84 | 168/198 | network/error branch lines |
| `apps/studio/src/features/audit-trail/AuditTrailScreen.tsx` | 100 | 249/249 | new |
| `apps/studio/src/features/audit-trail/AuditFilters.tsx` | 100 | 103/103 | new |
| `apps/studio/src/features/audit-trail/AuditEntryDetailDialog.tsx` | 100 | 80/80 | new |
| `apps/studio/src/features/audit-trail/auditTrailFormat.ts` | 100 | 23/23 | new |
| `apps/studio/src/features/audit-trail/auditTrailQueries.ts` | 87.09 | 81/93 | query-key/error branch lines |
| `apps/studio/vite.proxy.ts`, `apps/studio/vite.config.ts` | n/a (outside `src/**`) | — | exercised by `C-PRX` 18/18 and executed by `SEC` through `node --experimental-strip-types` |

Pre-existing low-coverage files remain untouched and are outside the change's
changed-file set (`src/main.tsx` 0, `src/lib/auth/cognito.ts` 10,
`src/lib/auth/AuthProvider.tsx` 51.9; `src/lib/api/tokenBridge.ts` 71.42).

Coverage notes:
- The coverage measurement used an ephemeral coverage provider and a temporary
  config outside the repository; the committed Vitest config and all manifests
  are unchanged. The standard `npm run test -w apps/studio` run (no coverage)
  passed 766/766 with no manifest change.
- **OBS-1 (advisory, non-blocking):** under coverage instrumentation with
  `--maxWorkers=1` the full suite passes 766/766; when the delivered
  `C-NAV::keeps the delivered Users and groups route and screen` test is run in
  isolation with `-t` *and* coverage enabled, jsdom's unimplemented
  `window.scrollTo` (TanStack Router scroll restoration) races the route mount
  and the screen test id is not found. The test passes without coverage and in
  the full coverage run. Suspected file:
  `apps/studio/src/test/adminNavigation.test.tsx:379`. Recorded for the owner
  as an advisory; it is not caused by this change's production code and the
  required suite is green.

## Threat-model verification evidence (V-1..V-18)

| Item | Evidence (test/check) | Result |
|---|---|---|
| V-1 Gate isolation | `C-NAV::renders AccessRefused naming admin at %s with zero admin requests`; gate-miss tests in C-RD/C-MR/C-AT (assert `rendered.calls` length 0 and no screen testid); `SEC::test_studio_security__source__screen_gate_issues_zero_requests_and_renders_no_admin_data` (RoleGate imports no query/client/fetch; screens wrap `<RoleGate roles={ADMIN_ROLES}>`) | PASS |
| V-2 Untrusted text | `SEC::test_studio_security__source__no_untrusted_html_constructs` (comment-stripped walk over the listed roots, detectors proven non-vacuous); `apps/studio/src/test/adminComponents.test.tsx::renders a markup-shaped server string as text with no HTML injection`; `RefusalBanner` renders `{reason}`/`{message}`/`{correlationId}` as text | PASS |
| V-3 Browser storage and logging | `SEC::test_studio_security__source__no_storage_or_logging_of_tokens_claims_or_keys` (no localStorage; sessionStorage only `lib/auth/cognito.ts` with `VERIFIER_KEY`/`STATE_KEY` and no token words; no `console.*` in non-test Studio sources; AuthProvider/clients memory-only); `C-SES` 3/3; delivered `orderOperationsSecurity.test.tsx` green | PASS |
| V-4 No credential surface | `C-MR::lists every profile field and binding with the secret reference as text and no credential control`; `C-DLG::offers no credential or password field and renders the secret reference as a plain text input with help text`; `SEC::test_studio_security__source__no_credential_field_or_embedded_credential`; `SEC::test_studio_security__server__no_credential_value_in_responses_audit_events_or_logs` (sentinels absent from responses, audit, events, logs) | PASS |
| V-5 Idempotency headers | `CT::test_studio_contract__declarations__idempotency_key_required_on_commands_and_absent_on_test`; `CT::test_studio_contract__declarations__merge_patch_content_type_on_the_three_patches`; `CT::test_studio_contract__headers__commands_require_key_and_test_accepts_none`; `C-CMD` cases (a)–(j); `C-MR`/`C-DLG` no-key connectivity call; `IT::test_studio_admin__commands__duplicate_submission_with_same_key_applies_once`; `SEC` static hook check (no key, no body) | PASS |
| V-6 Error mapping and cache clearing | Screen 403/409/503 tests in `C-RD`/`C-MR`/`C-AT`; `C-CMD` `(i)`/`(j)`; `SEC::test_studio_security__source__query_lifecycle_error_mapping_and_response_guards` (`expectList`/`expectRecord`, no hard-coded refusal text, `removeQueries` only on the `admin` prefix); `IT` non-admin 403 no change | PASS |
| V-7 Client wiring | `C-CFG` 8/8 (env, runtime-config override, same-origin for `''`/`'/'`, Bearer + correlation id, key/merge-patch preservation, test no-key); `CT::test_studio_contract__responses__shapes_match_contract_schemas`; `CT::test_studio_contract__generated_clients__in_sync_with_contracts` | PASS |
| V-8 Dev proxy | `C-PRX` 18/18; `SEC::test_studio_security__source__dev_proxy_guard_rejects_bad_targets_and_build_has_no_proxy` (executes `resolveModelRegistryProxyTarget` via `node --experimental-strip-types` over http, other host/Region, lookalike prefixes/suffixes, userinfo, path/query/hash, malformed; no raw echo; config has no rewrite/configure/onProxyReq/console; env literal absent from `src` and from `dist` build output) | PASS |
| V-9 Query lifecycle | `C-CMD::(i) useAdminRoles applies expectList (a non-JSON 200 throws) and uses staleTime 0 / refetchOnMount always with no refetchInterval`; `C-CMD::(i) useModelProfiles applies expectList (a non-JSON 200 throws) and uses staleTime 0 / refetchOnMount always with no refetchInterval`; `C-CMD::(i) useAgentBindings applies expectList (a non-JSON 200 throws) and uses staleTime 0 / refetchOnMount always with no refetchInterval`; `C-CMD::(i) the expectRecord guard rejects a non-JSON 200 and returns a JSON record`; `C-ADM` 21/21; `SEC::test_studio_security__source__query_lifecycle_error_mapping_and_response_guards`; `SEC::test_studio_security__source__role_profile_and_binding_form_invariants` (no polling/live subscription) | PASS |
| V-10 Role form | `C-RD` system-role name read-only + minimal diff + blank name; `C-A11Y` system-role dialog axe; `SEC::test_studio_security__source__role_profile_and_binding_form_invariants`; `IT::test_studio_admin__role_definitions__system_role_name_change_is_refused_and_conflict_leaves_one_role` | PASS |
| V-11 Profile form and binding | `C-DLG` 36/36 (edit excludes name/state, fallback `null` vs omitted, active-only choice, no-active hint, close sends nothing); `C-MR`; `SEC::test_studio_security__source__role_profile_and_binding_form_invariants`; `CT::test_studio_contract__request_bodies__validate_against_contract_schemas` (closed schemas reject name/state/agent) | PASS |
| V-12 Audit screen | `C-AT` 27/27 (filter query mapping incl. UTC ISO conversion, detail enabled only while open, 404 not-found, per-list error isolation); `C-A11Y` audit state/keyboard axe; `SEC` query-lifecycle static checks; `IT::test_studio_admin__audit__filters_narrow_the_read` | PASS |
| V-13 No client-side enforcement substitute | `SEC::test_studio_security__server__non_admin_refused_403_with_no_change_and_no_data` (server decisions on every admin read/command/test); `SEC::test_studio_security__server__policy_outage_fails_closed_with_503_never_allow`; `SEC` hard-coded-refusal-text scan; no 200 asserted under a policy deny | PASS |
| V-14 Deferred infra task | `INF` 22/22 (six sorted Studio forwarded paths incl. `/tmf-api/modelRegistryManagement/*`, Portal three paths, `VITE_MODEL_REGISTRY_API_BASE_URL: '/'`); `SEC::test_studio_security__source__infra_additive_lines_only_and_no_new_csp_origin_iam_secret_or_resource` (added lines only model-registry/runtime-config; `connect-src 'self'` unchanged; no IAM/secret/resource; `apiEndpoint` property and galaxy wiring only); `npm run synth` exit 0 (re-run on merged checkout), no cdk-nag findings; the pinned identity-access/model-registry contract digests are unchanged and there is no contract/AsyncAPI delta relative to the branch merge-base `896ec001` (main's merged orchestration contract edits are not this change's edits) | PASS |
| V-15 Scans | `npm audit --omit=dev` (root): 0 vulnerabilities; `npm audit --omit=dev -w apps/studio`: 0 vulnerabilities; `uvx pip-audit` SKIP (no Python lockfile changed; `uv.lock`/`pyproject.toml` unchanged via `SEC::test_studio_security__files__no_change_outside_declared_scope`); `test_secret_scan_gate.py` 19/19 | PASS |
| V-16 Tests | New suites: 34 Python tests passed (contract 10, integration 9, security 15), e2e spec 3 gated skipped cleanly; security suite covers non-admin 403 on every admin read/command/test, zero requests on the gate, no credential in response/audit/rendered text, no credential input, proxy guard rejections and build absence, tokens not in storage/logs, no new CSP origin, no new IAM/secret, seed precondition | PASS |
| V-17 Seed task | `SEED` 21/21 incl. `test_seed_gives_admin_the_admin_system_role`, `test_rerun_inserts_admin_role_once`, `test_existing_non_system_admin_role_is_corrected`, DSQL insert/correction/untouched SQL assertions; `IT::test_studio_admin__seed__admin_role_is_a_system_role_precondition` and `SEC::test_studio_security__seed__admin_role_is_a_system_role_precondition` execute task 4.1's assertion (fail loudly if absent); runbook/demo record the seeded system role | PASS |
| V-18 Sign-out cache reset | `C-SES` 3/3 (query + mutation caches empty on signedOut; untouched for signedIn/loading; no clear on first loading mount); `SEC::test_studio_security__source__session_cache_reset_clears_on_sign_out` (`SessionCacheReset` imported/rendered in `AppInner` below `AuthProvider`/`QueryClientProvider`, `[status, queryClient]`, clears only on `signedOut`, no storage, sole `queryClient.clear()` caller) | PASS |

## Operational evidence

- **Scope of the operational surface:** this change adds no endpoint, event
  producer, queue, consumer, durable workflow or agent; its runtime footprint is
  the Studio SPA (three new lazy admin routes and a shared admin module), the
  additive dev-seed custom-resource call and one additive CloudFront forwarding
  behavior. No server-side capacity change is introduced, so no service load
  test or p95 latency budget is applicable. Local in-process measurements are
  recorded instead as a baseline for the exercised handlers.
- **Measured local handler/code-path timings (this checkout, HEAD `9d5920ba`):**
  contract suite 1.55s for 10 tests exercising the real `identity_access` and
  `model_registry` routers through the WSGI doubles across all eight commands,
  both PATCH merge-patch payloads, the no-key connectivity test, invalid
  enum/date queries, and error statuses (400/403/404/409); integration suite
  1.87s for 9 tests (persistence on re-read, rebind resolution, events, audit
  filters, access flip); security suite 1.76s for 15 tests (non-admin 403 across
  17 admin operations, policy-outage 503 fail-closed, credential sentinel scan,
  delivered proxy-guard execution through node, 31 source/diff assertions).
  Studio component suite 19.10s for 766 tests (33 files) — no regression vs the
  baseline task-run count of 766 tests; coverage-instrumented run 64.85s (33
  files, 766 tests). Seed tests 0.71s (21 passed); infra stack tests 6.17s (22
  passed); secret-scan gate 1.06s (19 passed).
- **Invalid and unauthorized requests:** invalid enum/date audit filters and
  missing `Idempotency-Key` commands answer the server's 400 (`InvalidInput`,
  `MissingIdempotencyKey`) validated against the TMF `Error` schema; non-admin
  tokens answer 403 `Forbidden` for role create/update, platform audit reads
  (list and item), registry-audit reads (list and item), profile create/patch/
  delete/activate/deactivate, connectivity test, binding create/patch/delete —
  with zero row/table change, zero published events, zero provider transport
  calls and zero secret-value reads; only deny-path audit rows are written.
  Unauthenticated requests (no bearer) are the delivered TMF 401 `MissingToken`
  (contract harness negative-authentication path) and were not regressed.
- **Timeouts / bounded retries / fail closed:** policy-service outage test
  (`SEC::test_studio_security__server__policy_outage_fails_closed_with_503_never_allow`)
  returns 503 `PolicyServiceUnavailable` on both components with no data or
  change (never 200); the connectivity probe remains the delivered bounded,
  single-attempt probe; the only retry loop exercised is the client-side
  `Retry` on a 503 (same `Idempotency-Key`), asserted in `C-CMD` and the screen
  tests.
- **Duplicate delivery and recovery:** identical role command with the same
  `Idempotency-Key` replays the original 201 body (identity idempotency gateway,
  moto-backed) and creates exactly one row; identity PATCH replay returns the
  original body; model-registry duplicate profile create answers the server's
  409 and stores one row; a repeated rebind with the same key/body leaves one
  binding bound to `fast`; 503 save keeps values and retries with the same key;
  API/HTTP outages on the UI render `error-state` with the correlation id and a
  Retry that re-reads the failed query only.
- **Resource and cost evidence:** `INF` 22/22 asserts no new distribution, IAM
  role, secret or bucket; `SEC` asserts the granted infra diffs add only the
  model-registry forwarding/runtime-config/API-pick lines, the `apiEndpoint`
  property and the admin system-role seed lines; `npm run synth` exits 0 with no
  cdk-nag findings and no new suppression. No hourly-charged resource is added;
  the seed is idempotent (21/21) and the CloudFront behavior is same-origin
  forwarding only. Dev deployment, seed run on dev and hosted-Studio swap
  verification remain operator-gated in the deploy stage and are recorded there.
- **Exclusions:** no live cloud or deployed-environment checks were run or
  claimed (no `@pytest.mark.cloud` test was enabled; `GALAXY_RUN_CLOUD_TESTS`
  unset); the gated Playwright suite was recorded as skipped because its gate
  env vars are unset, and every scenario it would cover has a passing
  component/contract/integration/security test. No agent evals apply (no agent
  or model-profile behaviour changed; Studio emits/consumes no agent call).
- **Latency/throughput caveat:** the WSGI-double timings are single-process
  in-memory measurements (baseline, not a load test). No throughput figure is
  claimed for a deployed environment; the change adds no server compute, so the
  pre-deploy budget is unchanged.

## Merged-checkout notes

- **History (re-test 2):** HEAD `9d5920ba` is the merge of the branch commit
  `0df9309b` with `origin/main` `61ba630d`; `git merge-base HEAD origin/main`
  is `61ba630d`. The only delta since the prior re-test (`0df9309b`) is
  `docs/roadmap/consolidate-requirements-and-close-stakeholder-gaps.md` (one
  line, from the docs/roadmap-only commit `61ba630d`); product code, test
  files, contracts, services, simulators, agents, packages, infra and seed are
  unchanged. `git diff 61ba630d..HEAD -- contracts services simulators agents
  packages docs/architecture docs/adr CHANGELOG.md '**/package.json'
  '**/package-lock.json'` is empty, and the security file-list assertion
  (`SEC::test_studio_security__files__no_change_outside_declared_scope`) is
  green at this HEAD.
- **History (prior re-test):** HEAD `807656bb` (product commit) had
  parent/origin-main `896ec001`; main's merged work between `9ec87ce1` and
  `896ec001` touched `contracts/openapi/orchestration.yaml`,
  `contracts/asyncapi/orchestration.yaml`,
  `docs/adr/0053-plan-item-site-binding-at-creation.md` and
  `services/orchestration/**` (nine files) — none of these are edits by this
  change.
- **Two test-harness defects found and fixed in the prior re-test (`5ef9632d`,
  test files only; no production code changed, no assertion weakened; no test
  file changed in this re-test):**
  - **TH-1** (`tests/contract/test_studio_shell_and_admin.py`,
    `test_studio_contract__contracts__digest_guard_unchanged`): the combined
    digest over every contract file was pinned to the pre-merge set, so main's
    merged orchestration contract edits made it fail (`2f18f24a…` expected,
    `ec676338…` observed). Fixed to keep the pinned SHA-256 digests for the
    Studio-consumed contracts (identity-access + model-registry) and to assert
    no contract/AsyncAPI file was changed or added relative to the branch base
    (`git merge-base HEAD origin/main`), plus the unchanged 36-file count.
  - **TH-2** (`tests/security/test_studio_shell_and_admin.py`, `_base_ref()`):
    the scope and additive-diff assertions compared against the pre-merge
    commit `9ec87ce1`, so they flagged main's merged orchestration contract,
    service and ADR files as out-of-scope changes. Fixed to compute the branch
    base as `git merge-base HEAD origin/main` (with `main` then `HEAD`
    fallbacks); the no-change scope and additive-only infra diff assertions
    are otherwise unchanged and green.
- **Evidence digest:** progression `e42ecded…` (9ec87ce1) →
  `9dcf30bd9de3e71e04cbcdff0d8e4c7976431dcee753b236b7121559c26e6c5d` (807656bb,
  after the TH-1/TH-2 test-only fixes) →
  `b3474a476954f5e6ea1e8515930bc739821207504c8cb4beb4c5d4cbdb2c58e5` (9d5920ba,
  docs/roadmap-only merge; matches the assignment digest and was recorded with
  `evidence digest` immediately before and after the suites and was unchanged).
  `evidence check` and `validation check` are denied by the test-engineer role's
  shell permission policy; `evidence digest` is the digest source `evidence
  check` reads.
- **Known environment notes:** the AWS Lambda concurrency limit is 1,000 (not
  10); `tests/security/test_plan_item_sites.py::test_threat_model__v12` is a
  known one-off check from the previous change that compares the whole
  repository against commit `8e2f56b6` and fails on any branch that changes
  infra, apps or packages — it was not edited, and it is outside this change's
  required suites and was not run here.

## Accepted residuals (recorded, not defects)

From `factory/threat-model.md` §8 and repeated in
`docs/runbooks/studio-shell-and-admin.md` (asserted by
`SEC::test_studio_security__docs__accepted_residuals_recorded_with_owners_not_defects`):

| ID | Residual | Owner | Disposition |
|---|---|---|---|
| R1 / TM-3 | Non-admin authenticated reads of model-registry profiles/bindings (delivered `readModelRegistry` permit; UI narrows only) | `solution-architect` | Accepted; no credential value exposed; no open assertions weakened |
| R2 | Revoking the `admin` Cognito group takes effect only with a new access token | `solution-architect` | Accepted (delivered platform property; Cedar remains enforcement; runbook says sign in again) |
| R3 | Dev-proxy host guard accepts any `execute-api.us-east-2.amazonaws.com` subdomain | `technical-designer` (note) | Accepted; dev-only, loopback-bound, env var, not in bundle; runbook keeps "use the dev API endpoint" |
| R4 | Dev-seed preconditions (no admin role, no profiles/bindings) | `delivery-planner` + `devops-engineer` | Resolved by the additive seed (task 4.1) and the runbook/demo preconditions |
| R5 | Direct API calls bypass CloudFront/WAF | platform property | Accepted (APIs enforce JWT + Cedar themselves) |
| R6 | Platform/Cedar role names without a seeded `identity_role` row remain renamable by an admin | `solution-architect` (follow-up change) | Recorded, not blocking; caution in design/runbook |

## Write-scope-granted tasks 4.1 and 4.2

- **Task 4.1 (dev-seed `admin` system role):** landed — `seed.py`, `store.py`,
  `test_seed.py` changed; `uv run --directory infra/lambda/seed pytest tests -q`
  → 21 passed; the admin row is seeded `is_system = True` with the canonical
  description and an existing non-system row is converged by the single
  parameterized `UPDATE … WHERE name = %s AND is_system = false`; no new Cognito
  group/user/identity_user_role row/resource/IAM/secret.
- **Task 4.2 (deferred hosting):** landed — `infra/lib/model-registry-stack.ts`
  (`apiEndpoint`), `infra/lib/web-hosting-stack.ts` (prefix `/tmf-api/modelRegistryManagement/*`,
  Studio `apis` pick adds `modelRegistry`, Studio runtime config
  `VITE_MODEL_REGISTRY_API_BASE_URL: '/'`; Portal pick remains three,
  `connect-src 'self'` unchanged), `infra/bin/galaxy.ts`,
  `infra/test/web-hosting-stack.test.ts`; infra stack tests 22 passed; synth
  exits 0 clean. Hosted-Studio release verification remains the deploy-stage
  operator gate.

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Root-cause hypothesis | Owner |
|---|---|---|---|---|---|---|---|---|
| TH-1 (resolved in prior re-test; committed 5ef9632d) | major (test harness; fixed) | Contracts digest guard on the merged checkout | `uv run pytest tests/contract/test_studio_shell_and_admin.py::test_studio_contract__contracts__digest_guard_unchanged -q` (on merged HEAD before fix) | Contract digest guard green on the merged checkout | Combined whole-set digest mismatch (`ec676338…` vs pinned `2f18f24a…`) after main merged its orchestration contract edits | `tests/contract/test_studio_shell_and_admin.py` | Pre-merge whole-contract-set digest pin could not accommodate main's merged contracts; fixed to pin the Studio-consumed contracts and assert no contract delta vs branch merge-base | `test-engineer` |
| TH-2 (resolved in prior re-test; committed 5ef9632d) | major (test harness; fixed) | File-list scope assertion on the merged checkout | `uv run pytest tests/security/test_studio_shell_and_admin.py::test_studio_security__files__no_change_outside_declared_scope -q` (on merged HEAD before fix) | Scope assertion green on the merged checkout | Assertion flagged 12 main-merged files under contracts/, services/orchestration and docs/adr/0053 because `_base_ref()` used the pre-merge commit `9ec87ce1` | `tests/security/test_studio_shell_and_admin.py` | Fixed `_base_ref()` to `git merge-base HEAD origin/main`; scope and additive-diff assertions remain unchanged | `test-engineer` |
| OBS-1 (advisory, non-blocking) | minor (advisory) | Studio shell / delivered Users and groups route test under coverage instrumentation | `cd apps/studio && <ephemeral coverage config> npx vitest run --coverage -t "keeps the delivered Users and groups route and screen" src/test/adminNavigation.test.tsx` (note: the required `npm run test -w apps/studio` passes, and the full 33-file coverage run with `--maxWorkers=1` passes 766/766) | The delivered Users and groups screen test id is found under coverage too | With coverage enabled and the test isolated via `-t`, jsdom's unimplemented `window.scrollTo` (TanStack Router scroll restoration) throws during route load before the screen mounts; the test fails at `adminNavigation.test.tsx:379`; without coverage or in the full file/worker run it passes | `apps/studio/src/test/adminNavigation.test.tsx` (test-side timing; production scroll-restoration path unchanged by this change) | Coverage instrumentation slows module loading enough that the router's scroll-restoration `window.scrollTo` (jsdom not implemented) runs in the same client transaction before the route component mounts and rejects; test does not stub `window.scrollTo` | `frontend-developer` |

No blocker or major defects. All required suites are green, all 56 scenarios
have a passing test, coverage is ≥ 80% on the changed package and every changed
file, and the traceability matrix has 0 unmapped / 0 failing rows.

## Notes on evidence hygiene

This report contains no secret values, tokens, passwords or customer data. Only
secret **references** (for example `galaxy-model-anthropic-fast` identifiers)
and public identifiers are named. The credential sentinels used by the security
tests are harness-only fake values and are never quoted here or logged.

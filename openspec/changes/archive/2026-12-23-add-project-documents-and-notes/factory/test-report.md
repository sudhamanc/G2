# Test report: add-project-documents-and-notes

Verdict: **PASS**
Run: 2026-12-20T03:12:27Z · git ed11b369 · test-engineer (group 8: tasks 8.1–8.5 + the lld-2 SecretPatternContent contract shape test routed from board m-2296/m-2297)

Scope: test group 8 only — the scenario→test traceability matrix (8.1), the
contract suite (8.2), the local integration suite (8.3), the Playwright e2e
spec (8.4) and the event integration suite (8.5). The build's own unit suites
(`services/project-management/tests`, 775 tests) and the portal component
suites (`apps/project-portal`, 66 tests) are the developers' deliverables and
are re-run here as regression.

## Traceability

All **41 scenarios** of both spec deltas (32 project-management + 9
project-portal), each mapped to ≥1 passing automated test. Test ids are
`suite::test_name`; unit = `services/project-management/tests/`, contract =
`tests/contract/test_project_management_contract.py` (run through the real
router via `project_management_wsgi.py`), integration =
`tests/integration/test_project_documents_local.py`, vitest =
`apps/project-portal/src/test/`, e2e = `tests/e2e/project-portal-documents-notes.spec.ts`
(gated — see §Notes).

### project-management (32 scenarios)

| Requirement | Scenario | Test(s) | Result |
|---|---|---|---|
| Documents are attached to projects, sites and orders | Project-level document is attached and downloaded | contract::test_document_upload_round_trip_shapes · integration::test_upload_download_round_trip · unit::test_confirm_attaches_version_1_and_publishes_create_event · unit::test_get_document_content_presigns_after_authorization | PASS |
| ″ | Site-level document is attached | contract::test_site_scope_document_is_attached_and_filterable · integration::test_orderid_present_iff_order_tied (site-scope attach 201) · unit::test_list_documents_filters_by_site | PASS |
| ″ | Site of another project is rejected | contract::test_scope_target_not_in_project_is_400 · unit::test_intent_site_of_another_project_is_400 | PASS |
| ″ | Order of another customer is rejected | contract::test_scope_target_not_in_project_is_400 (document + note legs) | PASS |
| ″ | Missing document returns 404 | contract::test_unknown_document_note_and_requirement_ids_404 · unit::test_get_document_unknown_is_404 | PASS |
| Documents are typed against a controlled vocabulary | Document with a known type is accepted | contract::test_document_upload_round_trip_shapes (type `sow`, 201) · unit::test_confirm_attaches_version_1_and_publishes_create_event | PASS |
| ″ | Unknown type is rejected | contract::test_unknown_document_type_is_400 · unit::test_intent_unknown_type_is_400 | PASS |
| ″ | Missing type is rejected | contract::test_missing_document_type_is_400 | PASS |
| Documents are versioned per name, type and scope | Revised document becomes version 2 | contract::test_second_upload_bumps_the_version_and_publishes_the_version_event · integration::test_sequential_confirms_of_the_same_identity_version_one_header · unit::test_sequential_uploads_version_the_same_header | PASS |
| ″ | Same name at a different scope is a separate document | unit::test_different_scope_is_a_separate_document | PASS |
| ″ | A specific version is retrieved | unit::test_get_document_version_returns_immutable_metadata · unit::test_list_document_versions_oldest_first_with_current_flag | PASS |
| Uploads enforce file-type and size restrictions | Oversized file is rejected | contract::test_file_too_large_is_400_at_intent_and_confirm · unit::test_intent_oversized_file_is_400_file_too_large · unit::test_confirm_oversized_stored_object_is_400 | PASS |
| ″ | Disallowed file type is rejected | contract::test_unsupported_mime_is_400_at_intent_and_confirm · unit::test_intent_disallowed_mime_is_400_unsupported · unit::test_confirm_disallowed_stored_mime_is_400 | PASS |
| ″ | Configuration change takes effect without deployment | contract::test_configuration_change_takes_effect_without_deployment · unit::test_ttl_expiry_re_reads · unit::test_effective_vocabulary_is_known_union_custom | PASS |
| Document and note commands follow TMF630 conventions with idempotency | Duplicate document submission is idempotent | contract::test_duplicate_confirm_returns_the_original_with_one_version · unit::test_confirm_duplicate_key_returns_original_with_one_version | PASS |
| ″ | Documents are filtered and paged | unit::test_list_documents_paging_headers · unit::test_list_documents_filters_by_site · contract::test_document_upload_round_trip_shapes (paging headers) · contract::test_site_scope_document_is_attached_and_filterable | PASS |
| ″ | Unauthenticated request is refused | contract::test_unauthenticated_request_is_rejected_with_tmf_401 (parametrized over the document/note paths) · unit::test_intent_unauthenticated_is_401 · unit::test_create_note_unauthenticated_is_401 | PASS |
| Required document types are configuration and gate a checklist status | Missing required type is reported | unit::test_status_satisfied_and_missing · unit::test_status_shape_has_no_id_or_href · integration::test_new_version_does_not_un_satisfy_a_requirement (status happy path through the handler) | PASS |
| ″ | Site-scope document satisfies a site's status | unit::test_status_site_scope_union | PASS |
| ″ | New version does not un-satisfy a requirement | integration::test_new_version_does_not_un_satisfy_a_requirement | PASS |
| ″ | Configuration change is reflected immediately | unit::test_status_config_change_reflected_immediately | PASS |
| Generic notes are attachable to projects, sites and orders | Note is added on a site and listed | unit::test_create_note_success · unit::test_list_note_filters_by_site · contract::test_note_delete_non_author_is_403_note_still_exists (note create 201 leg) | PASS |
| ″ | Note text is required | contract::test_note_text_is_required · unit::test_create_note_empty_text_is_400 | PASS |
| ″ | Note on another project's order is rejected | contract::test_scope_target_not_in_project_is_400 (note leg) · unit::test_create_note_site_of_another_project_is_400 | PASS |
| ″ | Non-author cannot delete a note | contract::test_note_delete_non_author_is_403_note_still_exists · unit::test_delete_note_non_author_is_403_note_still_exists | PASS |
| ″ | Duplicate note submission is idempotent | unit::test_create_note_duplicate_key_returns_original_with_one_note | PASS |
| Document and note lifecycle changes are announced as events | Document upload publishes exactly one create event | integration::test_all_four_event_types_publish_exactly_once_with_full_envelopes · unit::test_first_version_publishes_exactly_one_create_event | PASS |
| ″ | New version publishes a version event | contract::test_second_upload_bumps_the_version_and_publishes_the_version_event · unit::test_second_version_publishes_version_event | PASS |
| ″ | Rejected upload publishes nothing | integration::test_rejected_operations_publish_nothing · unit::test_rejected_confirm_publishes_nothing · unit::test_intent_publishes_nothing · unit::test_rejected_note_create_publishes_nothing | PASS |
| Documents and notes are scoped to assigned customers | Unassigned customer's document is refused | unit::test_get_document_unassigned_customer_is_403_no_metadata · unit::test_list_documents_unassigned_customer_filter_is_403 · contract::test_unassigned_customer_document_and_note_refused (collection-filter leg; the per-item Cedar leg is the security suite's — harness policy fake is always-ALLOW, see §Notes) | PASS |
| ″ | Unassigned customer's note is refused | unit::test_list_note_unassigned_customer_is_403_no_data · unit::test_get_note_unassigned_customer_is_403 · contract collection-filter leg | PASS |
| ″ | Policy decision unavailable fails closed | integration::test_cedar_outage_refuses_every_command_fail_closed · contract::test_policy_unavailable_documents_notes_503_fail_closed · contract::test_policy_deny_documents_notes_403_no_presign · unit::test_intent_cedar_denial_issues_no_presign (the delivered mapping is 503 `PolicyServiceUnavailable` — design › Error model pins it verbatim; the scenario's observable — refused, nothing stored, no presign — holds) | PASS |

### project-portal (9 scenarios)

| Requirement | Scenario | Test(s) | Result |
|---|---|---|---|
| Documents are uploaded, typed and versioned in the portal | Project manager attaches a project document | vitest::documents "uploads successfully: intent → PUT → confirm closes the dialog and invalidates the list" · vitest::documents "lists documents with name, type, scope, version, author and upload date" · e2e::"PUT failure surfaces retry; confirm success bumps the version badge" (gated) | PASS |
| ″ | Rejected upload shows the reason | vitest::documents "an intent 400 shows the TMF message verbatim with the reason testid and lists nothing" · vitest::documents "a confirm 400 shows the reason and lists nothing" · e2e::"intent 400 shows the reason and lists nothing" (gated) | PASS |
| ″ | Documents are filtered by type | vitest::documents "filters the list by type through the API filter" | PASS |
| Document versions and downloads are visible in the portal | Version history and previous-version download | vitest::documentDetail "shows metadata and the version history with version 2 marked current" · vitest::documentDetail "downloads a previous version via getDocumentContent and opens the offered URL" · e2e::"version-history drawer and previous-version download" (gated) | PASS |
| ″ | Another customer's document is unreachable | vitest::documentDetail "another customer's document renders access-refused with no metadata" · e2e::"access refused on direct navigation to another customer's document" (gated) | PASS |
| Required-document gaps are shown per project and site | Missing required type is flagged | vitest::gapIndicator "renders the project banner with satisfied/missing states from the payload" · e2e::"gap indicator shows data-state per required type (never color alone)" (gated) | PASS |
| ″ | Per-site gap indicator | vitest::gapIndicator "renders the per-site badge for a site-scoped status" (design › UI shell reconciliation m-2249: the site detail page is not yet delivered; `GapIndicator` is target-generic and component-tested for all three targets) | PASS |
| Notes are addable and visible per project, site and order | Note is added and persists | vitest::notes "adds a note to a site target and shows it with author and timestamp" · vitest::notes "lists notes newest first with author and timestamp" · e2e::"notes panel: add, list, delete…" (gated) | PASS |
| ″ | Note appears live to another viewer | vitest::liveDocuments "a NoteCreateEvent lands in the open project notes panel" · vitest::liveEvents "the provider subscribes the user follow-ups channel and applies events" · e2e::"notes panel: add, list, delete and live update to a second viewer" (two browser contexts, gated) | PASS |

## Suites

| Suite | Command | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|---|
| project-management unit (regression) | `uv run pytest services/project-management/tests -q` | 775 | 0 | 0 | ~40 s |
| project-management contract (Schemathesis + explicit shape tests) | `uv run --with schemathesis pytest tests/contract/test_project_management_contract.py -q` | 193 | 0 | 9 xfailed (+3 xpassed — other change's pins) | ~67 s |
| documents/notes local integration (new, 8.3+8.5) | `uv run pytest tests/integration/test_project_documents_local.py -q` | 11 | 0 | 0 | ~1 s |
| shared-harness local integration (regression) | `uv run pytest tests/integration/test_entity_audit_trail_local.py tests/integration/test_reference_data_local.py -q` | 27 | 0 | 0 | ~1 s |
| portal component (regression) | `npm run test -w apps/project-portal` | 66 | 0 | 0 | ~2 s |
| Playwright e2e (gated, new) | `npx playwright test` | 0 | 0 | 11 (gated — see §Notes) | ~1 s |
| OpenSpec validation | `npx openspec validate add-project-documents-and-notes --strict` | valid | — | — | — |

Contract-suite detail: 193 passed = the Schemathesis generated conformance
cases (now including the 17 document/note operations — the conftest xfail pins
for this change's operations were lifted by this stage) + the explicit shape
tests. The 9 xfailed are the remaining contract-ahead-of-router operations of
**other** pending changes (unassignedQueue, projectAssignmentRule, checklist,
acceptance, overdue, follow-ups); the 3 xpassed (GET unassignedQueue, POST
projectAssignmentRule, GET myFollowUps) belong to add-pm-assignment-and-
checklists — its test stage lifts those pins, not this one.

Explicit shape tests added (task 8.2) — every error reason in the LLD table
(design › Error model) plus the TM-2 caps:
`InvalidInput` (missing type, empty note text, TM-2 oversized fileName/name/
description, control characters), `FileTooLarge` (intent + confirm),
`UnsupportedMimeType` (intent + stored-type-wins confirm),
`UnknownDocumentType`, `ScopeTargetNotInProject` (site/order × document/note),
`UploadNotFound`, `SecretPatternContent` (note + document name — the m-2296
snippet dropped in verbatim, value-absence asserted), `Unauthorized` (401,
extended to the new paths), `Forbidden` (policy deny, unassigned-customer
collection filter, non-admin requirement config, non-author note delete),
`NotFound` (document/version/note/requirement), `StateConflict` (duplicate
requirement), `PolicyServiceUnavailable` (Cedar deny + unavailable, no presign
before the decision), `UpstreamUnavailable` (status read-forward outage),
`PolicyUnavailable` (SSM cold outage). Plus the upload-protocol happy shapes,
idempotency replays, the configuration-change-without-deploy leg and the
documentType/uploadPolicy read shapes.

Integration suite detail (task 8.3 + 8.5): the two special tests pinned in
design › Test design hooks — (1) the same-name version race (lost-race
simulation through the real confirm handler: genuine `UniqueViolation` →
rollback → OCC retry → exactly one header, versions 1+2; plus the sequential
two-confirm variant) and (2) the fail-closed policy test (Cedar outage →
intent/confirm/note-create all refuse 503, **no presign call**, nothing
stored, no outbox row; SSM cold outage → 503 `PolicyUnavailable`; status
read-forward outage → 503 `UpstreamUnavailable` with `satisfied` never
computed) — plus the full upload→download round-trip (final-key format,
staging delete post-commit, RFC 5987 disposition, 15-min TTL) and the event
suite (exactly-one-event for all four types with full envelope shapes, zero
events on every rejection path, `correlationid` always populated, `orderid`
present iff order-tied, consumer dedupe on `data.eventId`).

**Local-DB note:** the design's "local PostgreSQL container for the DSQL
subset" has no container infrastructure in this repository — the established
pattern (`test_entity_audit_trail_local.py`, `test_reference_data_local.py`)
is the services' in-memory DSQL fake, which enforces the DDL's unique identity
index and version-row UNIQUE with genuine `psycopg.errors.UniqueViolation` /
`SerializationFailure` and real rollback semantics, plus moto for the
idempotency data plane. Task 8.3's verify criterion explicitly sanctions this
("the moto-only run covers handler logic with the unique-key-enforcing fake
store"); the local-container leg is the dev smoke (task 10.1).

## Coverage

`uv run pytest services/project-management/tests -q --cov=project_management`
— package total **87%** (threshold 80%). The files this change adds/changes:

| File | Lines % | Notes |
|---|---|---|
| documents.py | 92% | the upload legs, reads, requirement config + status |
| notes.py | 92% | note create/list/get/delete |
| document_storage.py | 98% | the S3 content client |
| upload_policy.py | 99% | the SSM policy reader |
| domain/__init__.py | 98% | incl. the new `secret_pattern_content` reason |
| events.py | 96% | the four event specs + writers |
| models.py | 100% | incl. the TM-2 caps |
| repository.py | 92% | header/version/requirement/note access |
| router.py | 66% | **shared file** — the uncovered lines are the other pending changes' resource dispatch (unassignedQueue, assignmentRule, checklist, acceptance, overdue, follow-ups) and the `return None` (unsupported-method) branches; the document/note dispatch is exercised by the contract suite |

The contract (193) and integration (11) suites additionally exercise the same
handlers (measured separately: documents.py 79% / 72% in those runs alone —
they are functional suites, not the coverage driver).

## Defects

None. No blocker or major defects found in this change's code. Observations
(not defects):

1. **Contract-harness policy fake is always-ALLOW** (pre-existing, documented
   in the harness docstring): the per-item unassigned-customer 403 is
   unreachable in the contract suite; it is proven by the unit suite
   (`test_get_document_unassigned_customer_is_403_no_metadata`,
   `test_get_note_unassigned_customer_is_403`) and the real-Cedar security
   suite. The contract suite covers the collection-filter 403 leg.
2. **Spec wording vs delivered mapping** (scenario "Policy decision
   unavailable fails closed" says "forbidden response"; the delivered mapping
   is 503 `PolicyServiceUnavailable`, pinned verbatim in design › Error model
   and asserted by the unit suite). The scenario's observable — refused,
   nothing stored — holds; no product-analyst issue raised (the design is the
   build oracle and pins the mapping explicitly).
3. **router.py coverage 66%** — shared file; the uncovered dispatch belongs
   to add-pm-assignment-and-checklists (its own test stage owns it).

## Agent evals

Not applicable — this change adds no agents, no MCP tools and no model
profiles (proposal › Out of scope; design › Agents and MCP). The `ai-agents`
eval obligation is untouched.

## Notes

- **Playwright e2e is gated** (the `reference-data.spec.ts` /
  `identity-signin.spec.ts` pattern): the portal talks to the deployed
  Cognito + API, so `tests/e2e/project-portal-documents-notes.spec.ts` skips
  unless `GALAXY_PORTAL_BASE_URL` + `GALAXY_E2E_USERNAME` +
  `GALAXY_E2E_PASSWORD` + `GALAXY_E2E_PROJECT_ID` are provided. It is green
  (11 skipped) locally and runs against dev after the task 10.1 deploy. The
  `data-testid`s are the delivered portal's conventions
  (`upload-{intent,put,confirm}-error` with the reason code as its own hook,
  `document-versions-drawer`, `document-download-v<n>`,
  `gap-item-<type>[data-state]`, `notes-panel-<target>`,
  `document-access-refused`); the login form field names follow the
  identity-signin spec's Cognito managed-login conventions and must be
  re-verified against the deployed app at the deploy stage.
- **Board m-2297** (backend-developer review-request, lld-2 / m-2245): the
  SecretPatternContent contract shape test is dropped in verbatim
  (`test_secret_pattern_note_content_is_a_clean_400`, with `NOTES` added
  beside the other path constants) and passes; the document-name leg and the
  no-error-leak value-absence assertion are covered by
  `test_secret_pattern_document_name_is_400_naming_the_field`. The review-
  request's risky spots were re-verified: no handler path lets
  `SecretLeakError` escape as a 500 (the three command handlers map it —
  contract suite asserts the clean 400 on all three legs), the 400 message
  names the field only (value absent asserted), and no outbox row is
  published for a rejected create (integration suite: zero events on every
  rejection path).
- **Contract pins lifted** (board m-2010 / m-2015 protocol): the
  document/note labels were removed from
  `_PM_CONTRACT_AHEAD_OF_ROUTER_XFAIL` in `tests/contract/conftest.py` and
  the operation-count pin re-pinned to the contract's final 72 (the router
  implements every document/note path). The remaining pins belong to other
  pending changes.
---

# Addendum: DSQL migration-fix re-test (board m-2589 / m-2594, commit 7c8cf348)

Verdict: **PASS** (verification of the pd deploy-blocker fix only — the
original verdict above stands unchanged)
Run: 2026-12-22T10:05Z · git 17a7d6d0 (fix under test: 7c8cf348) · test-engineer

Scope: regression verification of the DSQL-compatible migration fix in
`services/project-management` — migrations 0029/0031/0050/0115/0116/0117 +
new backfills 0051/0122, `repository.py` `source='native'` write,
`tests/test_migrations.py`. No pd spec scenario changed; the 41-scenario
matrix above is re-proven by the green unit + contract + integration suites.

## Exit-criteria results

| # | Criterion | Result | Evidence |
|---|---|---|---|
| 1 | Six migrations DSQL-compliant | PASS | 0029/0115 ADD COLUMN nullable (no NOT NULL/DEFAULT — matches the DSQL user guide ALTER TABLE page: ADD COLUMN accepts only `data_type [STORAGE …]`); 0031 `ALTER COLUMN … DROP NOT NULL` is listed supported on the same page; 0050/0116 `ADD CONSTRAINT … CHECK … NOT VALID` is the mandated DSQL form; 0117 `ALTER TABLE ASYNC … VALIDATE CONSTRAINT` supported. No CREATE TYPE, no TRUNCATE, one DDL per file, DML-only backfills (DSQL rule 9). Guard test `test_no_add_column_carries_not_null_or_default` scans every ALTER TABLE ADD COLUMN clause in the whole bundle. |
| 2 | Backfills idempotent + correct ranges | PASS | 0051 `UPDATE … SET execution_readiness='pending' WHERE execution_readiness IS NULL` and 0122 `UPDATE … SET source='native' WHERE source IS NULL` — no-ops on re-run. Ranges per factory decision m-1647: 0051 ∈ #15's 0029–0059, 0122 ∈ #20's 0115–0139; no collision with #16 (0060–0089) / #18 (0090–0114). Ordering sound: NULL rows pass the NOT VALID CHECKs (NULL IN (…) is UNKNOWN — standard SQL three-valued logic, DSQL is PostgreSQL-compatible), so 0051-after-0050 and 0122-after-0117 are safe; 0122's backfill is a subset of the 0116 enum so the async validation succeeds either way. |
| 3 | `source='native'` written explicitly + pinned | PASS (gap fixed by test-engineer) | `repository.py:_INSERT_APPOINTMENT` writes the literal `'native'` (14-column VALUES); flowback path writes `'external'` explicitly (pinned by `test_flowback_consumer.py::…` line 160). **Gap found:** no test pinned the native insert (the flowback guard seeds rows directly, bypassing `insert_appointment`). Added `test_insert_appointment_writes_source_native_explicitly` (commit 17a7d6d0) — asserts source='native', attribution columns NULL. Readiness symmetry confirmed: both project INSERTs write 'pending' explicitly; `events.py` reads NULL as 'pending'. |
| 4 | Package gates | PASS | `uv run pytest services/project-management/tests -q` → **779 passed** (778 + the new pin), 0 failed; `ruff check` + `ruff format --check` clean; `mypy --strict src/project_management/repository.py` clean (test-file mypy noise pre-existing, unchanged by the new test). Coverage: package TOTAL 87% lines; `repository.py` 92%. **Migration-bundle parity:** `infra/lambda/project-management-migrations` parity test FAILS by design right now — the bundle is stale (6 drifted files + 0051/0122 missing; `cmp` confirms the drift set is exactly the changed files, nothing unexpected). Re-sync is the devops-engineer's next step per the handoff (deploy retry plan §8); it turns green on re-sync and is NOT a defect of 7c8cf348. |
| 5 | No regression vs traced pd scenarios | PASS | Contract suite `uv run --with schemathesis pytest tests/contract/test_project_management_contract.py -q` → 193 passed, 9 xfailed, 3 xpassed (the xpassed are the pre-existing other-change pins, identical to the 2026-12-20 run); local integration `tests/integration/test_project_documents_local.py` → 11 passed, 1 skipped. All 41 matrix scenarios' unit legs live in the green 779-test suite. |

## Defects

None against backend-developer. One test-side gap found and fixed in-scope
(criterion 3, commit 17a7d6d0). One pending item for **devops-engineer**
(not a defect): re-sync `infra/lambda/project-management-migrations/…/sql/`
from `services/project-management/{migrations,outbox}` before the redeploy —
the parity test gates it. Reinforces m-2589's process ask: the parity test
belongs in a build gate for any change touching `services/*/migrations/`.

## Verdict

**PASS** — devops may re-sync the bundle and redeploy Galaxy-dev-ProjectManagement
(task 10.1 retry). Final confirmation that DSQL accepts every statement form
comes from the live redeploy (the 10.5-style gate precedent).

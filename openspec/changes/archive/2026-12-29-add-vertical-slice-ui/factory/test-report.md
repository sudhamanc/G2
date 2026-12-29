# Test report: add-vertical-slice-ui

Verdict: **PASS** (re-test after the F-1 fix; three minor pre-existing advisory defects, see §Defects)
Validation receipt: `68c09475-fa19-4ee1-aa1f-abea750a6e30:1`
Implementation digest: `de38c716de2803b901600c78da73e77fe1a1ad42c874508eca98c66fc5f78c7a`
Run: 2026-12-28T02:41:32Z · git `a56c4409271b7ed4b755e19746d733bcab3363e6` (base; implementation uncommitted in the working tree)

Independent re-verification (test stage, re-test receipt after the code-review
F-1 fix) of the frontend-only thin vertical slice (`apps/studio`,
`apps/project-portal`, `packages/ui-kit`; threat-model §6; tasks 4.1–4.4).
The implementation changed after the first receipt (F-1 fix in
`apps/studio/src/features/order-operations/FalloutQueue.tsx`,
`FalloutQueueScreen.tsx` and `apps/studio/src/test/falloutQueueScreen.test.tsx`),
so the first digest
`21cc14d58a1de3d9728908747dbe514b824ced1182ed566b942b1d305dbab9e1` is stale and
this receipt supersedes it. The digest was recomputed with
`node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-vertical-slice-ui`
immediately before the suites and immediately after them: both runs returned
`de38c716de2803b901600c78da73e77fe1a1ad42c874508eca98c66fc5f78c7a`.
`validation check add-vertical-slice-ui` returned the assigned
`68c09475-fa19-4ee1-aa1f-abea750a6e30:1` before and after the suites. Only
`openspec/changes/add-vertical-slice-ui/factory/test-report.md` was written by
this re-test; production code, specs, design, tasks and the e2e/security specs
were not modified by the test engineer. The coverage provider
`@vitest/coverage-v8@3.2.7` was already present (no reinstall; manifest/lockfile
md5 identical: `9460b72bdc75f6bb928ad8e304c3eb00` `package.json`,
`b82093c3383803e10a72149e330c93eb` `package-lock.json`,
`f4fea474c3d7fa252f3f35d009f26d2e` `packages/ui-kit/package.json`).

## Traceability

Every one of the **37 spec scenarios** (23 `studio` + 14 `project-portal`) maps
to at least one named passing automated test. Tests are named after their
scenario (`capability__requirement_slug__scenario_slug` in the `describe`).
All listed component/hook tests passed in the runs recorded in §Suites
(`apps/studio` 258/258 — includes the two new F-1 screen-level regression
tests, `apps/project-portal` 167/167, `@galaxy/ui-kit` 122/122). The two new
gated Playwright specs cleanly skip when their env is unset (see §Suites and
§Operational evidence).

### studio (23 scenarios)

| Capability | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| studio | Order-operations screen shows an order's plan graph from status projections | Selecting an order from the plan list opens its plan graph | `apps/studio/src/test/ordersScreen.test.tsx::studio__order_ops_plan_graph__select_order_from_list` (`shows po-1 and po-2 with plan state and jeopardy labels and icons`, `open link navigates to the order route`) + `studioShell.test.tsx::studio__shell__operations_routes` (`renders OrderDetailScreen at /operations/orders/$orderId`) | ✅ pass |
| studio | same | Plan graph shows items, dependencies, states, point of no return and generation | `apps/studio/src/test/orderDetail.test.tsx::studio__order_ops_plan_graph__shows_items_dependencies_ponr_generation` (`renders po-1 generation 2, plan state active, order jeopardy, counts 3/1/0, item states, PONR and dependency`) | ✅ pass |
| studio | same | Status is read from status projections only | `apps/studio/src/test/orderDetail.test.tsx::studio__order_ops_plan_graph__reads_projections_only` (`requests only projection operations and displays the projection states`) + `orderOperationsQueries.test.tsx::studio__order_operations_queries__projection_reads_only` (`calls only the projection operations and never an execution-history path`) | ✅ pass |
| studio | Order-operations screen gates access and reports load failures | User without the order-operations role is refused with no data | `apps/studio/src/test/ordersScreen.test.tsx::studio__order_ops_gate__role_refused_no_reads` (`shows access-refused and issues zero reads for a role outside ORDER_OPERATIONS_VIEW_ROLES`) + `orderDetail.test.tsx::studio__order_ops_gate__role_refused_no_reads` (`shows access-refused with zero reads and no subscription for a caller without the role`) + `studioFoundation.test.tsx::studio__foundation__role_gate` (`shows access-refused naming the required roles and issues zero client calls on a miss`) | ✅ pass |
| studio | same | A platform refusal renders as access refused | `apps/studio/src/test/orderDetail.test.tsx::studio__order_ops_gate__server_403_access_refused` (`renders access-refused with Forbidden/corr-3 and no order, plan or fallout data`, `renders any 403 as access refused even when another projection fails`) + `ordersScreen.test.tsx::studio__orders_screen__states` (`renders access-refused with reason and correlation id and no rows on 403`) | ✅ pass |
| studio | same | A projection failure renders a retryable error with its correlation id | `apps/studio/src/test/orderDetail.test.tsx::studio__order_ops_gate__projection_503_error_retry` (`shows error-state with corr-9 and Retry re-reads the failed projection`, `Retry refetches every failed query of the view`) | ✅ pass |
| studio | same | An order with no plan renders a not-found state | `apps/studio/src/test/orderDetail.test.tsx::studio__order_ops_gate__order_not_found` (`shows order-not-found naming the order when lookup is empty and status is null`, `shows order-not-found when the resolved plan is null`) | ✅ pass |
| studio | Plan graph, order status and fallout queue update live from events | A plan-item completion updates the graph live | `apps/studio/src/test/orderOperationsLive.test.tsx::studio__order_ops_live__plan_item_completed_live` (`updates pi-2 to completed from a PlanItemStateChangeEvent without a reload`) | ✅ pass |
| studio | same | A dependent item starting updates the graph live | `apps/studio/src/test/orderOperationsLive.test.tsx::studio__order_ops_live__dependent_item_running_live` (`shows pi-3 running after a PlanItemStateChangeEvent without a reload`) | ✅ pass |
| studio | same | Jeopardy is raised and cleared live | `apps/studio/src/test/orderOperationsLive.test.tsx::studio__order_ops_live__jeopardy_raised_cleared_live` (`adds and clears the in-jeopardy label and icon on pi-2 and the order`) | ✅ pass |
| studio | same | A fallout event adds the item to the fallout queue live | `apps/studio/src/test/orderOperationsLive.test.tsx::studio__order_ops_live__fallout_event_adds_queue_live` (`adds pi-7 with its step name and adapter-timeout to the order queue and shows fallout`) | ✅ pass |
| studio | same | A redelivered event leaves the display unchanged | `apps/studio/src/test/orderOperationsLive.test.tsx::studio__order_ops_live__redelivered_event_unchanged` (`causes one invalidation and refetch on a redelivered event id and leaves pi-2 completed once`) | ✅ pass |
| studio | same | An event of another order changes nothing | `apps/studio/src/test/orderOperationsLive.test.tsx::studio__order_ops_live__other_order_event_no_change` (`leaves po-1 graph, status and fallout queue unchanged for a po-2 event`) | ✅ pass |
| studio | same | A screen with no live connection shows the stale banner from first load | `apps/studio/src/test/orderOperationsLive.test.tsx::studio__order_ops_live__no_endpoint_stale_banner_first_load` (`shows the stale banner from first load and polls every query at FALLBACK_POLL_MS`) + `studioShell.test.tsx::studio__shell__live_status` (`shows the stale banner with data-reason not-configured from first load when endpoint is null`) | ✅ pass |
| studio | same | A lost live connection shows a stale banner and slow refresh | `apps/studio/src/test/orderOperationsLive.test.tsx::studio__order_ops_live__lost_connection_stale_banner_and_reconnect` (`shows the disconnected stale banner, keeps the last status and resumes on reconnect`) | ✅ pass |
| studio | Fallout queue applies confirmed retry, skip and compensate actions | Fallout queue lists open tasks across orders only | `apps/studio/src/test/falloutQueueScreen.test.tsx::studio__order_ops_fallout__global_open_queue_only` (`lists ft-2 and ft-4 across both orders with step, reason and attempts and omits resolved ft-1`, `resolves PONR from the plan-item projection: Compensate offered pre-PONR only`) | ✅ pass |
| studio | same | Retry is applied once after confirmation | `apps/studio/src/test/falloutQueue.test.tsx::studio__order_ops_fallout__retry_confirmed_once` (`posts { action: "retry" } with Idempotency-Key, closes the dialog, shows status and refreshes the queue`) + `orderOperationsLive.test.tsx::studio__order_ops_fallout__skip_and_compensate_post_actions` (`skip posts { action: "skip" } with an Idempotency-Key`, `compensate posts { action: "compensate" } with an Idempotency-Key`) + `falloutQueueScreen.test.tsx::studio__fallout_queue_screen__status_banner_kept_when_queue_empties` (`a 200 on the last open task refreshes to fallout-empty while fallout-action-status stays visible` — F-1 regression) | ✅ pass |
| studio | same | Dismissing the confirmation sends no action | `apps/studio/src/test/falloutQueue.test.tsx::studio__order_ops_fallout__dismiss_sends_nothing` (`dismissing the confirmation sends no POST and keeps the item listed`) + `::studio__order_ops_fallout__keyboard_navigation` (`opens with the keyboard and closes on Escape without sending a POST`) | ✅ pass |
| studio | same | Skip releases dependent items | `apps/studio/src/test/orderOperationsLive.test.tsx::studio__order_ops_fallout__skip_releases_dependents_live` (`skips ft-4: pi-4 becomes skipped, pi-5 leaves pending and ft-4 leaves the queue`) + `falloutQueue.test.tsx::studio__order_ops_fallout__skip_and_compensate_post_actions` (`skip posts { action: "skip" } with an Idempotency-Key`) | ✅ pass |
| studio | same | Compensate is offered only before the point of no return | `apps/studio/src/test/falloutQueue.test.tsx::studio__order_ops_fallout__compensate_offered_pre_ponr_only` (`offers Compensate only when the job pastPONR is explicitly false and never offers cancel`, `hides Compensate when pastPONR is not explicitly false (fail closed)`) + `orderOperationsLive.test.tsx::studio__order_ops_fallout__compensate_offered_pre_ponr_only` (`compensates ft-2: pi-2 becomes compensating then compensated and ft-2 leaves the queue`) | ✅ pass |
| studio | same | A refused action shows the error and refreshes the queue | `apps/studio/src/test/falloutQueue.test.tsx::studio__order_ops_fallout__conflict_shown_queue_refreshed` (`a 409 Conflict renders reason and correlation id, closes the dialog and refreshes the queue`) + `falloutQueueScreen.test.tsx::studio__order_ops_fallout__conflict_shown_queue_refreshed` (`a 409 Conflict renders the banner with reason and correlation id and refreshes the queue`) + `falloutQueueScreen.test.tsx::studio__fallout_queue_screen__refusal_banner_kept_when_queue_empties` (`a 409 on the last open task refreshes to fallout-empty while the refusal banner stays visible` — F-1 regression) | ✅ pass |
| studio | same | A forbidden action leaves the item in fallout | `apps/studio/src/test/falloutQueue.test.tsx::studio__order_ops_fallout__forbidden_shown_item_stays` (`a 403 Forbidden renders the banner and leaves the item in the open queue`) | ✅ pass |
| studio | same | Duplicate confirmation does not act twice | `apps/studio/src/test/falloutQueue.test.tsx::studio__order_ops_fallout__same_key_resubmitted_once` (`the same confirmation resubmitted twice carries the same Idempotency-Key`) + `::studio__order_ops_fallout__new_confirmation_new_key` (`a new confirmation creates a new key and a 200 clears the previous error banner`) | ✅ pass |

### project-portal (14 scenarios)

| Capability | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| project-portal | Project status view shows sites, services and milestones from projections | Project shows per-site service status | `apps/project-portal/src/test/projectStatus.test.tsx::portal__project_status_view__sites_and_services` (`shows site-a rolled-up status with OTT Security completed and DIA inProgress, and site-b pending, with labels, tones and icons`) | ✅ pass |
| project-portal | same | Milestone due date, state and jeopardy reason are shown | `apps/project-portal/src/test/projectStatus.test.tsx::portal__project_status_view__milestone_due_state_jeopardy_reason` (`shows ms-2 due 2027-03-31 with pending state, an in-jeopardy badge/icon and its reason naming oi-9`) | ✅ pass |
| project-portal | same | An achieved milestone and completed services are shown | `apps/project-portal/src/test/projectStatus.test.tsx::portal__project_status_view__achieved_milestone_completed_services` (`shows every service completed and ms-1 achieved with its achieved date`) | ✅ pass |
| project-portal | same | Status is read from the project projections only | `apps/project-portal/src/test/projectStatus.test.tsx::portal__project_status_view__reads_projections_only` (`requests only customerProject, projectSite and milestone with limit 100 and shows projection states verbatim`) | ✅ pass |
| project-portal | Project status view reports empty, failed and refused loads explicitly | A project with no sites shows an empty state | `apps/project-portal/src/test/projectStatus.test.tsx::portal__project_status_states__no_sites_empty` (`shows project-sites-empty for proj-2 and fabricates no services or statuses`) | ✅ pass |
| project-portal | same | A projection failure shows a retryable error with its correlation id | `apps/project-portal/src/test/projectStatus.test.tsx::portal__project_status_states__sites_503_error_retry` (`shows error-correlation-id corr-7 inside the sites table and Retry re-reads the site projection while the rest stays`) | ✅ pass |
| project-portal | same | An unassigned customer's project is access refused | `apps/project-portal/src/test/projectStatus.test.tsx::portal__project_status_states__unassigned_customer_refused` (`renders access-refused with reason and correlation id, no data and zero site/milestone calls when proj-9 is 403`) + `portalQueries.test.tsx::portal__project_queries__downstream_reads_gated_on_project` (`issues zero site/milestone reads when the project query is refused (403 unassigned)`) | ✅ pass |
| project-portal | Project order and site status updates live without a reload | A service moving to in progress updates live | `apps/project-portal/src/test/projectStatusLive.test.tsx::portal__project_status_live__service_in_progress_live` (`updates site-b and its OTT Security service to inProgress from the projection re-read without a reload`) | ✅ pass |
| project-portal | same | A milestone entering jeopardy appears live | `apps/project-portal/src/test/projectStatusLive.test.tsx::portal__project_status_live__milestone_jeopardy_live` (`shows ms-2 in jeopardy with the badge, icon and reason, and removes them when cleared`) | ✅ pass |
| project-portal | same | Completion appears live | `apps/project-portal/src/test/projectStatusLive.test.tsx::portal__project_status_live__completion_live` (`shows the service completed and ms-1 achieved with its achieved date from the event pair`) | ✅ pass |
| project-portal | same | A redelivered event leaves the display unchanged | `apps/project-portal/src/test/projectStatusLive.test.tsx::portal__project_status_live__redelivered_event_unchanged` (`causes one invalidation/refetch for the same id twice and leaves the display unchanged`) | ✅ pass |
| project-portal | same | An event of another project changes nothing | `apps/project-portal/src/test/projectStatusLive.test.tsx::portal__project_status_live__other_project_event_no_change` (`does not refetch any open proj-1 key and displays no other-customer data`) | ✅ pass |
| project-portal | same | A view with no live connection shows the stale banner from first load | `apps/project-portal/src/test/projectStatusLive.test.tsx::portal__project_status_live__no_endpoint_stale_banner_first_load` (`shows the not-configured stale banner from first load and polls every status query at FALLBACK_POLL_MS`) | ✅ pass |
| project-portal | same | A lost live connection shows a stale banner and slow refresh | `apps/project-portal/src/test/projectStatusLive.test.tsx::portal__project_status_live__lost_connection_stale_banner_and_reconnect` (`shows the disconnected banner, keeps the last status and 30 s poll, then reconnects and resumes updates`) | ✅ pass |

### Review focus items (`tasks.md` › Review focus, 5 items)

| Review focus item | Input / condition the specs leave open | Test(s) pinning the expected behavior | Result |
|---|---|---|---|
| Malformed or hostile order identifier in the open-by-order form | `..`, `.`, `po-1?x=1`, `po-1#frag`, `/`, leading/trailing dots, whitespace, empty, >128 characters | `apps/studio/src/test/orderOperationsSecurity.test.tsx::studio__orders_screen__order_id_validation` (14 rejected cases — inline `order-open-error` `role=alert`, no navigation, zero new calls; accepted trimmed `po-1`/UUID reach `params.path.orderId` on `/orderStatus/{orderId}` and `params.query.orderId` on `/processFlow`), `ordersScreen.test.tsx::studio__orders_screen__open_by_identifier` (keyboard), `tests/security/test_vertical_slice_ui_security.py::test_channel_segment_and_order_id_patterns_are_pinned_in_source` (source regex compiled and exercised against the hostile inputs) | ✅ pass |
| Fallout task whose plan-item projection is loading or missing | Step name and PONR unknown | `apps/studio/src/test/falloutQueue.test.tsx::studio__order_ops_fallout__compensate_offered_pre_ponr_only` (`shows "Loading step…" while jobs are pending, then "—" once settled, with Compensate hidden`, `hides Compensate when pastPONR is not explicitly false (fail closed)`), `::studio__order_ops_fallout__rows_and_columns` (`renders an em dash for missing optional fields and a settled missing job`); `falloutQueueScreen.test.tsx::studio__order_ops_fallout__global_open_queue_only` (`resolves PONR from the plan-item projection: Compensate offered pre-PONR only`) | ✅ pass |
| Stale or duplicated fallout confirmation | Task already resolved, post-PONR compensate, same confirmation resubmitted | `apps/studio/src/test/falloutQueue.test.tsx::studio__order_ops_fallout__conflict_shown_queue_refreshed`, `::studio__order_ops_fallout__forbidden_shown_item_stays`, `::studio__order_ops_fallout__same_key_resubmitted_once`, `::studio__order_ops_fallout__new_confirmation_new_key`, `::studio__order_ops_fallout__dismiss_sends_nothing`; `orderOperationsLive.test.tsx::studio__order_ops_fallout__compensate_offered_pre_ponr_only`; `falloutQueueScreen.test.tsx::studio__fallout_queue_screen__refusal_banner_kept_when_queue_empties` and `::studio__fallout_queue_screen__status_banner_kept_when_queue_empties` (F-1 regression: the refusal/status banner survives a refresh that empties the global queue) | ✅ pass |
| Identifier that cannot form a valid channel segment, or a live event for another order/project | 51-character or slash-containing id; a `po-2` event while `po-1` is open | `packages/ui-kit/src/__tests__/liveChannels.test.ts` (valid UUID/`po-1`; `null` for `-leading`, `-trailing`, lone `-`, 51-character, slash/dot/underscore segments), `apps/studio/src/test/orderOperationsSecurity.test.tsx::studio__security__channel_segment_validation` (invalid segment ⇒ no subscribe frame, valid ⇒ channel + caller JWT), `studioLiveInvalidation.test.tsx::studio__live_invalidation__event_map` (`an event for po-2 invalidates no po-1 key`, `never invalidates a bare orderPlan or orderStatus prefix and never duplicates a key`), `portal liveEvents.test.tsx::projectIdFromPaths (task 3.2)` (`derives the project id only from an exact /projects/{valid segment} path`), `projectStatusLive.test.tsx::portal__project_status_live__other_project_event_no_change`, `orderOperationsLive.test.tsx::studio__order_ops_live__other_order_event_no_change`; `tests/security/test_vertical_slice_ui_security.py::test_channel_segment_and_order_id_patterns_are_pinned_in_source` | ✅ pass |
| Projection values outside the seeded vocabulary and optional date fields | Unknown/omitted status, missing `achievedDate`, non-midnight-UTC `dueDate` | `packages/ui-kit/src/__tests__/statusBadge.test.tsx::StatusBadge` (unknown status keeps raw label + `pending` tone), `apps/project-portal/src/test/projectStatus.test.tsx::portal__project_status_view__unknown_status_and_dates` (`renders unknown statuses with their raw label and the pending tone, a missing achieved date as —, and UTC calendar due dates`), `apps/studio/src/test/orderDetail.test.tsx::studio__order_ops_plan_graph__shows_items_dependencies_ponr_generation` (`renders projection values verbatim without fabricating missing optional fields`, `renders an em dash for missing order-status count fields`), `packages/ui-kit/src/__tests__/planGraph.test.tsx::PlanGraph` | ✅ pass |

### Threat-model §6 verification items (13 items)

| # | Verification item | Test(s) / check | Result |
|---|---|---|---|
| 1 | Transport rejects non-`wss://`, opens no socket with a null token, never logs frames/headers/tokens | `packages/ui-kit/src/__tests__/liveTransport.test.tsx` (`rejects every non-wss endpoint without opening a socket`, `opens no socket when getAccessToken() returns null`, `never logs frames, headers, tokens or Authorization values`); `apps/project-portal/src/test/liveEvents.test.tsx` (`rejects non-wss endpoints without opening a socket and opens no socket without a token`); `packages/ui-kit/src/__tests__/liveEventsProvider.test.tsx` (`opens no socket without an access token`); `ordersSecurity.test.tsx::studio__security__source_walk_appsync_api_key` (`never logs frames, headers, tokens or Authorization in the live transport or event modules`); `tests/security/test_vertical_slice_ui_security.py::test_fallback_poll_constant_and_wss_only_transport`, `::test_no_console_logging_in_live_transport_and_event_modules` | ✅ pass |
| 2 | Live provider disconnects the socket on sign-out/unmount and re-registers active subscriptions on reconnect | `packages/ui-kit/src/__tests__/liveEventsProvider.test.tsx` (`disconnects on unmount and never reconnects`, `cancels a pending reconnect on unmount`, `disconnects on sign-out and restores open subscriptions on the next session`, `records a subscription before the socket connects and re-registers it on each reconnect`); `apps/studio/src/test/studioLiveInvalidation.test.tsx::studio__live_wrapper__provider` (`opens no transport when signed out (enabled is false)`) | ✅ pass |
| 3 | New events invalidate only (no `patchEventCache`), never a bare `['orderPlan']`/`['orderStatus']` prefix; another order touches no open-view key | `apps/studio/src/test/studioLiveInvalidation.test.tsx::studio__live_invalidation__event_map` (`applyStudioEventToCache invalidates the mapped keys without patching cached data`, `never invalidates a bare orderPlan or orderStatus prefix and never duplicates a key`, `an event for po-2 invalidates no po-1 key`, `maps an unknown event type to no keys (the 30 s poll is the backstop)`, `ignores an event without an orderId (no key of any order is invalidated)`); `apps/project-portal/src/test/liveInvalidation.test.tsx` (`new event types invalidate only — no cache patch` parameterised cases); `projectStatusLive.test.tsx::portal__project_status_live__other_project_event_no_change`; `orderOperationsLive.test.tsx::studio__order_ops_live__other_order_event_no_change` | ✅ pass |
| 4 | Studio `RoleGate` miss issues **zero** reads; API 403 renders `AccessRefused` with reason + correlation id and no data; Portal 403 disables site/milestone queries | `apps/studio/src/test/ordersScreen.test.tsx::studio__order_ops_gate__role_refused_no_reads`, `orderDetail.test.tsx::studio__order_ops_gate__role_refused_no_reads`, `falloutQueueScreen.test.tsx::studio__fallout_queue_screen__role_gate`, `studioFoundation.test.tsx::studio__foundation__role_gate` (`shows access-refused naming the required roles and issues zero client calls on a miss`); `orderDetail.test.tsx::studio__order_ops_gate__server_403_access_refused`; `ordersScreen.test.tsx::studio__orders_screen__states` (403); `falloutQueueScreen.test.tsx::studio__fallout_queue_screen__server_403_access_refused`; `projectStatus.test.tsx::portal__project_status_states__unassigned_customer_refused`; `portalQueries.test.tsx::portal__project_queries__downstream_reads_gated_on_project` (`issues zero site/milestone reads when the project query is refused (403 unassigned)`) | ✅ pass |
| 5 | Fallout POST body `{action}` only; `Idempotency-Key` present and identical on resubmission of one dialog; a dismiss sends no POST; compensate absent unless `pastPONR === false` | `apps/studio/src/test/falloutQueue.test.tsx::studio__order_ops_fallout__retry_confirmed_once`, `::studio__order_ops_fallout__skip_and_compensate_post_actions`, `::studio__order_ops_fallout__same_key_resubmitted_once`, `::studio__order_ops_fallout__new_confirmation_new_key`, `::studio__order_ops_fallout__dismiss_sends_nothing`, `::studio__order_ops_fallout__compensate_offered_pre_ponr_only`; `orderOperationsQueries.test.tsx::studio__order_operations_queries__fallout_action_mutation` (`posts { action } with the Idempotency-Key header and invalidates ...`); `tests/e2e/studio-order-operations.spec.ts` live leg (gated — header + `{ action: "retry" }` asserted when `VITE_APPSYNC_EVENTS_URL` is configured) | ✅ pass (component; e2e gated/skipped) |
| 6 | No `dangerouslySetInnerHTML` in the new views/components | `apps/studio/src/test/orderOperationsSecurity.test.tsx::studio__security__source_walk_appsync_api_key` (`keeps no dangerouslySetInnerHTML in the seven guarded views/components`); `apps/project-portal/src/test/projectStatus.test.tsx::portal__project_status_view__no_dangerous_html`; `packages/ui-kit/src/__tests__/planGraph.test.tsx::PlanGraph` (`renders server text as text nodes and keeps no dangerouslySetInnerHTML in the shared plan components`); `tests/security/test_vertical_slice_ui_security.py::test_no_dangerously_set_inner_html_in_production_source` | ✅ pass |
| 7 | Extended no-API-key source assertion covers `packages/ui-kit/src`, `apps/studio/src`, `apps/project-portal/src`; `FALLBACK_POLL_MS >= 30_000` asserted; `npm audit --omit=dev` on the three changed packages | `apps/studio/src/test/orderOperationsSecurity.test.tsx::studio__security__source_walk_appsync_api_key` (`has no AppSync API key assignment and no VITE_APPSYNC*KEY* env in any source file`, `reads only the non-secret VITE_APPSYNC_EVENTS_URL live endpoint from the build env`); `apps/project-portal/src/test/liveEvents.test.tsx::AppSync subscription wiring (TM-1, task 3.2)` (`no AppSync events API key exists anywhere in the portal source`, `the fallback poll is never faster than 30 s (O-1)`); `packages/ui-kit/src/__tests__/liveCache.test.ts::FALLBACK_POLL_MS (threat-model D1)`; `orderOperationsSecurity.test.tsx::studio__security__fallback_poll_bound` (`FALLBACK_POLL_MS is 30_000 and never faster`, `the Studio and Portal projection hooks use FALLBACK_POLL_MS, never a hard-coded interval`); `apps/project-portal/src/test/liveInvalidation.test.tsx::FALLBACK_POLL_MS re-export (task 3.3)`; `npm audit --omit=dev` on `@galaxy/ui-kit`, `@galaxy/studio`, `@galaxy/project-portal` → 0 vulnerabilities each; `tests/security/test_vertical_slice_ui_security.py` (`test_no_appsync_api_key_or_key_env_in_frontend_source`, `test_no_token_or_secret_writes_to_web_storage`, `test_fallback_poll_constant_and_wss_only_transport`) | ✅ pass |
| 8 | Studio role gate is convenience only; legacy `order-operations` alias normalised; `integrationEngineer`/`customerProjectManager` refused the screen | `apps/studio/src/test/studioFoundation.test.tsx::studio__foundation__order_operations_view_roles` (`accepts orderOperations, admin and the legacy order-operations alias`, `refuses catalogManager, customerProjectManager and integrationEngineer`); `studioShell.test.tsx::studio__shell__nav_links` (`hides the Orders and Fallout nav links for catalogManager`); `studioShell.test.tsx::studio__shell__operations_role_gate` (direct navigation without the role renders `access-refused` with zero calls) | ✅ pass |
| 9 | Projections only (no execution-history path); portal reads only `customerProject`/`projectSite`/`milestone`; limit 100; `X-Total-Count` footer bounds | `apps/studio/src/test/orderDetail.test.tsx::studio__order_ops_plan_graph__reads_projections_only`; `orderOperationsQueries.test.tsx::studio__order_operations_queries__projection_reads_only`; `apps/project-portal/src/test/projectStatus.test.tsx::portal__project_status_view__reads_projections_only`; `portalQueries.test.tsx::portal__project_queries__use_project_sites` / `__use_project_milestones`; `projectStatus.test.tsx::portal__project_status_view__paging_footer`; `ordersScreen.test.tsx::studio__orders_screen__states` (footer note); `falloutQueueScreen.test.tsx::studio__fallout_queue_screen__footer_note` | ✅ pass |
| 10 | Error precedence and correlation ids: any 403 wins; 404 not-found only where specified; 503 retryable with correlation id; unassigned project 403 with zero downstream reads | `apps/studio/src/test/orderDetail.test.tsx::studio__order_ops_gate__server_403_access_refused` (`renders any 403 as access refused even when another projection fails`), `::studio__order_ops_gate__projection_503_error_retry`; `falloutQueueScreen.test.tsx::studio__fallout_queue_screen__server_403_access_refused` (`any 403 wins: a 403 on the plan-item projection renders access-refused with no rows`); `apps/project-portal/src/test/projectStatus.test.tsx::portal__project_status_states__unassigned_customer_refused`, `::portal__project_status_states__project_not_found`, `::portal__project_status_states__project_error_retry`, `::portal__project_status_states__milestones_error_retry`; `portalQueries.test.tsx::portal__project_queries__use_project` (ApiError rethrown unchanged) | ✅ pass |
| 11 | Live connection state chrome: `live-indicator` states, `live-stale-banner` `data-reason`, `role=status`, reconnect backoff bounded and reset, seen-id FIFO bounded 500 | `packages/ui-kit/src/__tests__/liveEventsProvider.test.tsx` (`LiveEventsProvider — no live connection`, `— connection states`, `— reconnect backoff (threat-model D1)` (`doubles from 1 s, caps at 30 s and resets after a successful connect`, `uses injected delays exactly and repeats the last one`), `— events` (`bounds the seen ids with seenLimit`, `applies a repeated event id once across channels and reconnects`)); `packages/ui-kit/src/__tests__/liveCache.test.ts::SeenEventIds (threat-model T5, D1)` (eviction at 500); `studioShell.test.tsx::studio__shell__live_status`; `orderOperationsLive.test.tsx::studio__order_ops_live__no_endpoint_stale_banner_first_load` / `__lost_connection_stale_banner_and_reconnect`; `projectStatusLive.test.tsx::portal__project_status_live__no_endpoint_stale_banner_first_load` / `__lost_connection_stale_banner_and_reconnect` | ✅ pass |
| 12 | LLD-D8 `subscribe_error` is subscription-scoped (session stays connected, refused-id data ignored, healthy channel delivers, no reconnect/backoff reset; re-subscribed once on next socket after genuine loss) | `packages/ui-kit/src/__tests__/liveTransport.test.tsx::createWebSocketTransport — subscriptions` (`accepts subscribe_success and treats subscribe_error as subscription-scoped (LLD-D8)`, `re-subscribes active channels on the new socket after a reconnect and re-subscribe does not duplicate`); `liveEventsProvider.test.tsx::LiveEventsProvider — with the AppSync Events transport` (`keeps the session connected on a refused subscription, then re-subscribes both channels after a keep-alive timeout`); `apps/project-portal/src/test/liveEvents.test.tsx` (`treats subscribe_error as subscription-scoped (LLD-D8)`, `re-subscribes a refused channel once only on the next socket after a genuine close (LLD-D8)`) | ✅ pass |
| 13 | Accessibility (WCAG 2.2 AA): status labels + icons with `data-tone`, `role=alert`/`role=status`, axe on `PlanGraph`/`AccessRefused`/`FalloutQueue` dialog open/screens/Portal view | `packages/ui-kit/src/__tests__/a11y.test.tsx`, `statusBadge.test.tsx`, `accessRefused.test.tsx`, `planGraph.test.tsx`; `apps/studio/src/test/falloutQueue.test.tsx::studio__order_ops_fallout__accessibility`; `ordersScreen.test.tsx::studio__orders_screen__states` (`is axe-clean`); `orderDetail.test.tsx::studio__order_ops_screen__accessibility`; `falloutQueueScreen.test.tsx::studio__fallout_queue_screen__accessibility`; `apps/project-portal/src/test/projectStatus.test.tsx::portal__project_status_view__accessibility` | ✅ pass |

## Suites

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `npm run test -w @galaxy/ui-kit -- --coverage` (13 files) | 122 | 0 | 0 | 2.31s |
| `npm run test -w apps/studio -- --coverage` (12 files; includes the two new F-1 regression tests) | 258 | 0 | 0 | 5.06s |
| `npm run test -w apps/project-portal` (configured suite, 15 files) | 167 | 0 | 0 | 3.79s |
| `npm run test -w apps/project-portal -- --coverage …` (default workers, 15 files) — first test run; not re-run in this re-test | 166 | 1 | 0 | 4.62s — **DEF-1** (pre-existing timing test, see §Defects; test files untouched) |
| `npm run test -w apps/project-portal -- src/test/queue.test.tsx --coverage` (re-run of the DEF-1 failing test alone) | 7 | 0 | 0 | — (passes; not flaky in isolation) |
| `npm run test -w apps/project-portal -- --maxWorkers=1 --coverage …` (15 files; coverage measurement) | 167 | 0 | 0 | 15.58s |
| `uv run pytest tests/security/test_vertical_slice_ui_security.py -q` (9 tests) | 9 | 0 | 0 | 0.28s |
| `npx playwright test` (all 5 specs: existing 11 + new 6 tests) | 0 | 0 | 17 | exit 0 — clean gated skip (env unset) |
| `npx playwright test tests/e2e/studio-order-operations.spec.ts tests/e2e/portal-project-status.spec.ts` | 0 | 0 | 6 | exit 0 — clean gated skip (env unset) |

Additional gates (commands run in the assigned checkout, exit codes read from
the full output):

| Gate | Result |
|---|---|
| `npm run typecheck` (60 workspaces) | ✅ exit 0, 60/60 pass (~17s this run) |
| `npm run lint` | ⚠️ exit 1 — 59/60 workspaces pass **including `packages/ui-kit`, `apps/studio`, `apps/project-portal`**; only untouched `services/identity-access` fails 11 × I001 (pre-existing **DEF-2**; `uv run ruff check services/identity-access` from the repo root passes) |
| `npm run build -w apps/studio` | ✅ exit 0 (`dist/index.html` 0.40 kB, CSS 13.30 kB, JS 472.35 kB / gzip 149.88 kB; built in 636ms) |
| `npm run build -w apps/project-portal` | ✅ exit 0 (`dist/index.html` 0.41 kB, CSS 18.45 kB, JS 496.47 kB / gzip 152.90 kB; built in 611ms) |
| `npm run build -w @galaxy/ui-kit` | ✅ exit 0 (`tsc --noEmit`) |
| `npx openspec validate add-vertical-slice-ui --strict` | ✅ exit 0 — `Change 'add-vertical-slice-ui' is valid` |
| `npx --yes @redocly/cli lint contracts/openapi/orchestration.yaml contracts/openapi/project-management.yaml` | ✅ exit 0 — valid; 2 pre-existing `operation-2xx-response` warnings on `projectAcceptance` (accepted, unrelated) |
| `npm audit --omit=dev --workspace @galaxy/ui-kit` / `@galaxy/studio` / `@galaxy/project-portal` | ✅ 0 vulnerabilities each |
| No changes under `contracts/`, `services/`, `infra/`, `packages/api-clients/src/generated/` | ✅ `git status --porcelain -- …` empty; asserted in `tests/security/test_vertical_slice_ui_security.py::test_protected_paths_are_untouched_by_the_change_scope` and `::test_consumed_contracts_and_generated_clients_are_pinned` |
| Playwright spec typecheck (`npx tsc --noEmit --strict …` on the two new specs) | ✅ exit 0 |
| Coverage provider | `@vitest/coverage-v8@3.2.7` already present (no reinstall in this re-test); `package.json`, `package-lock.json` and `packages/ui-kit/package.json` md5 hashes identical before/after (manifest/lockfile untouched) |

## Coverage

Line coverage on the three changed packages (threshold 80%, v8 provider);
changed modules called out.

| Package | Lines % | Notes |
|---|---|---|
| `packages/ui-kit` | **98.49%** (1114/1131) | changed modules: `PlanGraph.tsx` 100, `AccessRefused.tsx` 100, `StatusBadge.tsx` 100, `index.ts` 100, `live/LiveEvents.tsx` 100, `live/cache.ts` 100, `live/channels.ts` 100, `live/transport.ts` 97.11 (a few uncovered branch lines in the v8 text report; protocol, wss/null-token rejection, timeout and no-logging assertions all pass); `live/types.ts` is type-only (no executable lines) |
| `apps/studio` | **90.99%** (2405/2643) | changed modules (after the F-1 fix): `RoleGate.tsx` 100, `FalloutQueue.tsx` 100 lines / 94.91 branches (new `useFalloutActions`/`FalloutActionBanner` controlled path), `FalloutQueueScreen.tsx` 100 lines / 100 branches (banner now owned at screen level), `OrdersScreen.tsx` 100, `OrderDetailScreen.tsx` 97.53, `features/order-operations/queries.ts` 87.56, `lib/events/LiveEventsProvider.tsx` 100, `lib/events/invalidation.ts` 100, `RootLayout.tsx` 98.61, `router.tsx` 100, `App.tsx` 100, `lib/auth/config.ts` 100; lower figures are pre-existing `lib/auth/cognito.ts` 10, `AuthProvider.tsx` 51.9 and `main.tsx` 0 (untested entry/bootstrap, unchanged by this change) |
| `apps/project-portal` | **84.99%** (3075/3618) | changed modules: `routes/ProjectStatusView.tsx` 100, `lib/events/LiveEventsProvider.tsx` 100, `lib/events/invalidation.ts` 100, `lib/events/transport.ts` 100, `components/LiveStatus.tsx` 100, `hooks/queries.ts` 90.65, `routes/RootLayout.tsx` 98.38; lower figures are pre-existing `lib/auth/*` (11.52), `App.tsx`/`SessionGate.tsx`/`main.tsx` 0 and pre-existing views (`ProjectDetailView` 78.55, `QueueView` 84.25) |

All three changed packages and every changed module are ≥ 80% lines; error
paths (400/403/404/409/503, network, 401-no-token, wss rejection, timeout,
invalid input) are covered.

## Operational evidence

This change adds **no service, endpoint, infrastructure or data store** — it
is a browser-only slice reading existing event-fed projections over the
generated REST clients, plus one existing command (`POST /falloutTask/{id}/actions`).
The dev/demo leg is the spec-defined **no-live-connection path** (ADR-0034 /
m-2843; AppSync Events provisioning, bridge fan-out and the channel authorizer
are pinned to `wire-walking-skeleton-demo` row 9 / a dedicated live-channel
change). There is therefore no deployed path on which to run a load or
end-to-end live latency measurement in this change; that exclusion is flagged
as missing evidence below.

What was measured/executed (representative):

- **Suite timings / resource baseline:** ui-kit 122 tests in 2.31s; Studio 258
  tests in 5.06s; Portal 167 tests in 3.79s (single-worker coverage run 15.58s);
  the 9-test security suite 0.28s; Playwright parses/runs 17 tests as clean
  gated skips. Bundle baselines from the app builds: Studio 472.35 kB JS (gzip
  149.88 kB) + 13.30 kB CSS, built in 636ms; Portal 496.47 kB JS (gzip 152.90
  kB) + 18.45 kB CSS, built in 611ms.
- **Invalid and unauthorized requests:** open-by-order hostile identifiers (14
  cases: empty/whitespace/`/`/`?`/`#`/`.`/`..`/leading-trailing dots/embedded
  slash/query/fragment/space/>128 chars) rejected inline with zero new API
  requests and no navigation; channel segments (`-leading`, `-trailing`, lone
  `-`, 51-char, slash, dot, empty, wildcard, percent-encoded) return `null` and
  send **no** subscribe frame; `RoleGate` miss issues **zero** reads/subscriptions;
  API 403 renders `AccessRefused` with reason + correlation id and no data; an
  unassigned PM's 403 triggers **zero** site/milestone reads (downstream queries
  gated on the project read); compensating refusal (409 `Conflict`/`corr-4`,
  403 `Forbidden`/`corr-5`, 404, 5xx, network) renders the banner and refreshes
  the queue while a forbidden action leaves the item in fallout. **F-1
  regression (verified in this re-test):** a 409 on the last open task whose
  `onSettled` refresh returns `[]` keeps `fallout-action-error` (role=alert,
  reason `Conflict`, message, correlation `corr-4`) visibly alongside
  `fallout-empty`, removes the row and still posts `{action:"retry"}` with one
  `Idempotency-Key`; the 200 counterpart keeps `fallout-action-status`
  alongside `fallout-empty`; the order-scoped panel (standalone `FalloutQueue`,
  no controlled actions) keeps its inline banner unchanged.
- **Timeouts and bounded retries:** transport rejects non-`wss://`, opens no
  socket without a token, closes on the acknowledgement timeout and on the
  `connectionTimeoutMs` keep-alive watchdog (`ka` frames reset it);
  `FALLBACK_POLL_MS = 30_000` pinned (never faster, asserted in ui-kit, Studio,
  Portal and the Python security test); reconnect backoff is
  `min(1000 * 2^n, 30_000)` ms with ±20% jitter and resets on each successful
  connect (injected delays asserted exactly); the seen-id FIFO is bounded at
  500 per session. No retry is duplicated at two layers: projection reads poll
  (30s), the fallout command is idempotent (`Idempotency-Key`), and live events
  only invalidate.
- **Duplicate delivery and recovery:** a redelivered event id causes one
  invalidation/refetch and leaves the display unchanged (Studio + Portal);
  the same confirmation resubmitted carries the same `Idempotency-Key` and a
  new confirmation rotates the key; `subscribe_error` is subscription-scoped
  (socket stays open, session stays `connected`, refused-id data ignored,
  healthy channels keep delivering, no reconnect/backoff reset, retried once
  on the next socket after a genuine loss); a lost connection shows
  `live-stale-banner` `data-reason="disconnected"`, keeps the last status,
  polls at 30s and resumes updates on reconnect; Retry re-reads the failed
  projection.
- **Idempotent/duplicate command semantics:** `POST /falloutTask/{id}/actions`
  body is `{action}` only; a dismiss sends no POST; compensations are hidden
  unless the plan-item projection says `pastPONR === false` (fail closed); the
  server-side PONR/task-state 409 enforcement is the delivered orchestration
  handler test (unchanged by this change).
- **Accepted/deferred controls (not defects — pinned for the provisioning
  change):** AppSync connection limits (D2), least-privilege authorizer/bridge
  IAM and `cdk synth`/cdk-nag verification (E3), and the deferred bridge/contract
  carry-forwards (ADV-2: validate the event `orderid` segment before publishing;
  the new `listMilestone` `orderId` filter inherits Cedar + assigned-customer
  row-scoping and is bridge-M2M only). Also accepted per ADR-0034/m-2843: no
  AppSync provisioning in this change (no-live leg: stale banner from first load
  + `FALLBACK_POLL_MS`); milestone jeopardy is display-only over the seeded
  forward-seam signal with producer/consumer reconciliation scheduled in
  `wire-walking-skeleton-demo` row 9.
- **Missing / excluded live evidence (flagged):** a deployed live-channel
  connectivity, fan-out, authorizer decision and end-to-end event-to-UI latency
  measurement could not be taken because the AppSync Events API, bridge and
  authorizer are not provisioned in this frontend-only change; the live legs of
  both Playwright specs are gated on `VITE_APPSYNC_EVENTS_URL` and skipped in
  this environment (env unset), as are the gated specs' credential-gated flows.
  The live-leg Playwright tests inject the AppSync Events frame protocol and
  patch the projection re-read deterministically, so they will assert the
  delivered client end to end once a configured build and seeded data exist.
  The unit/component tests use fake transports/clients; no real network or AWS
  call is made by this change's verification.

## Agent evals

N/A — this change adds no agent, MCP tool, model profile or eval set
(threat-model §4: prompt injection / tool overreach N/A).

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Root-cause hypothesis | Owner |
|---|---|---|---|---|---|---|---|---|
| DEF-1 | minor (advisory; pre-existing, not caused by this change) | Not a change scenario — existing Portal `/queue` test (task 10.1) exposed by the coverage run | `npm run test -w apps/project-portal -- --coverage --coverage.reporter=text --coverage.reporter=json-summary` (default workers) | 167 passed / 0 failed and a coverage summary; the list resolves before assertions | 166 passed / 1 failed on two consecutive runs: `src/test/queue.test.tsx:50` `getByTestId('queue-row-proj-1')` not found while the component is still rendering `table-loading`; `npm run test -w apps/project-portal` (no coverage) passes 167/167 and `npm run test -w apps/project-portal -- src/test/queue.test.tsx --coverage` passes 7/7 | `apps/project-portal/src/test/queue.test.tsx` (line 50) | The test asserts synchronously right after `renderRoute('/queue', …)` without awaiting the async `useUnassignedQueue` query; under v8 coverage instrumentation and parallel workers the query promise resolves after the assertion, so the table is still loading. Replace the synchronous `getByTestId` with `await screen.findByTestId(...)`/`waitFor`. The file is untouched by this change (passes in the configured `npm run test -w apps/project-portal`). | frontend-developer |
| DEF-2 | minor (advisory; pre-existing, out of scope) | Not a change scenario — repository lint gate (`npm run lint`) reported by task 4.1 | `npm run lint` (or `cd services/identity-access && uv run ruff check .`) | exit 0 across all workspaces (the three changed workspaces already pass) | exit 1: `services/identity-access` reports 11 × I001 import-order errors in `tests/conftest.py` and 10 test modules (untouched vs base `a56c4409`); `uv run ruff check services/identity-access` from the repo root passes with 0 errors; 59/60 workspaces pass lint | `services/identity-access/tests/{conftest.py,test_*.py}` (untouched) and `scripts/workspace-tasks.mjs` lint invocation | `workspace-tasks.mjs` runs `uv run ruff check .` with cwd set to the workspace directory; ruff 0.17.6 then treats `services/identity-access/pyproject.toml` (no `src` first-party config) as the project root and its isort classification differs from the same ruff run from the repository root, where the suite passes. The files are unchanged from `6c0ee917` (the earlier lint-debt fix) and from base HEAD. | backend-developer |
| DEF-3 | minor (advisory; pre-existing, not caused by this change; recorded as F-2 in `review-code.md`) | Not a change scenario — existing Portal `/oversight` test (`oversightOverdue.test.tsx`) timing flake | `npm run test -w apps/project-portal -- --run` (observed once by code review) or `npm run test -w apps/project-portal -- src/test/oversightOverdue.test.tsx` | deterministic 167/167 from the configured suite | Code review recorded one full-run red at `oversightOverdue.test.tsx:48` (`getByTestId('oversight-row-proj-1')` not found while the async query was still rendering); immediate rerun 167/167 and the file alone 7/7; same class as DEF-1; the file is unchanged vs base `a56c4409`. In this re-test the configured suite passed 167/167. | `apps/project-portal/src/test/oversightOverdue.test.tsx` (lines 46-48) | Synchronous `getByTestId` after `await renderRoute` without awaiting the async query; under load the query resolves after the assertion. Replace with `await screen.findByTestId(...)`/`waitFor`. Pre-existing; outside this change's write scope. | frontend-developer |

All three recorded defects (DEF-1, DEF-2, DEF-3) are **minor and advisory**:
they are pre-existing and outside the change's write scope; the changed
packages' lint, tests, builds and coverage are green. None is a defect of the
`add-vertical-slice-ui` implementation, and none blocks the 37-scenario, §6 or
coverage acceptance criteria. DEF-1's repro was recorded in the first test
run and has not been re-run in this re-test; the test files it concerns are
unchanged.

### Code-review findings status (F-1..F-9)

| Finding | Severity / disposition | Owner | Status in this re-test / evidence |
|---|---|---|---|
| F-1 | major / actionable | frontend-developer | **Fixed and verified.** `FalloutQueue.tsx` now exports `useFalloutActions` + `FalloutActionBanner` and accepts an optional controlled `actions` prop (standalone behavior unchanged); `FalloutQueueScreen.tsx` owns the actions state and renders `FalloutActionBanner` above the state content; `OrderDetailScreen` still renders `FalloutQueue` without `actions` (order-scoped inline banner unchanged). Two new screen-level regression tests pass: `studio__fallout_queue_screen__refusal_banner_kept_when_queue_empties` (409 on the last open task → queue refresh `[]` → `fallout-action-error` with `Conflict`/`corr-4` alongside `fallout-empty`, row gone, POST `{action:"retry"}` + `Idempotency-Key`) and `studio__fallout_queue_screen__status_banner_kept_when_queue_empties` (200 → `fallout-action-status` alongside `fallout-empty`). Studio suite 258/258; coverage 90.99% lines. Code-reviewer verifies and closes its F-1 thread. |
| F-2 | minor / advisory | frontend-developer | Recorded as **DEF-3** above (pre-existing Portal `oversightOverdue.test.tsx` timing flake; same class as DEF-1). |
| F-3 | minor / advisory | frontend-developer | Carried advisory — React `act(...)` warnings in the new Studio/Portal test output; jsdom canvas noise from axe is pre-existing. Not a failure of any scenario or suite. |
| F-4 | nit / advisory | frontend-developer | Carried advisory — stale `AnyRouter` workarounds and untyped route params remain after routes landed (`OrdersScreen.tsx`, `OrderDetailScreen.tsx`). Non-blocking; no runtime defect observed. |
| F-5 | nit / advisory | frontend-developer | Carried advisory — a dismissed confirmation reuses its `Idempotency-Key` on the next confirmation (no POST was sent with the old key; same-key resubmission and new-confirmation tests cover the important cases). |
| F-6 | nit / advisory | frontend-developer | Carried advisory — `applyLiveEvent` is exported/tested but unused by both apps (dead public API). |
| F-7 | minor / advisory | tech-writer | Carried advisory — demo doc status note still labels the two Playwright specs as pending test-stage tasks; neither affects the delivered tests. |
| F-8 | minor / advisory | frontend-developer | Carried advisory — `RootLayout` probes the live context via `try/catch` to tolerate a provider-less test render; existing auth tests stay green. |
| F-9 | minor / advisory | technical-designer | Carried advisory — pin one-channel-per-event or context-aware dedupe in the provisioning contract; no code defect in this change (the provider dedupe is as designed; tests assert the delivered behavior). |

F-3..F-9 are advisory and non-blocking; none is a defect of the
implementation under test and each is recorded here for transparency with its
owning role.

## Acceptance summary

- 37/37 spec scenarios mapped to named passing automated tests (23 studio + 14
  project-portal); 5/5 Review focus items pinned; 13/13 threat-model §6
  verification items proven or explicitly gated/accepted as pinned. The Studio
  fallout-refusal scenario (and the stale/duplicate-confirmation review focus
  item) now cite the new screen-level regression test
  `studio__fallout_queue_screen__refusal_banner_kept_when_queue_empties`,
  closing the F-1 test gap.
- Suites: ui-kit 122/122, studio 258/258 (was 256; +2 F-1 regression tests),
  project-portal 167/167 (standard suite; coverage run 167/167 at
  `--maxWorkers=1`), security suite 9/9, gated Playwright 6 new tests (17
  total) cleanly skipped (env unset; exit 0).
- Coverage ≥ 80% lines per changed package: ui-kit 98.49%, studio 90.99% (was
  90.90%), project-portal 84.99%.
- `npx openspec validate add-vertical-slice-ui --strict` passes; Redocly lint
  exits 0 (2 pre-existing warnings); both app builds exit 0; typecheck 60/60
  workspaces; dependency audits clean; protected paths untouched; manifest and
  lockfile md5 unchanged.
- Implementation digest verified identical immediately before and after the
  suites (`de38c716de2803b901600c78da73e77fe1a1ad42c874508eca98c66fc5f78c7a`);
  validation receipt `68c09475-fa19-4ee1-aa1f-abea750a6e30:1` confirmed before
  and after the suites.
- Recorded advisories: DEF-1 (pre-existing Portal `queue.test.tsx` timing
  flake under default-worker coverage), DEF-2 (pre-existing
  `services/identity-access` ruff I001 under workspace lint), DEF-3 (F-2,
  pre-existing Portal `oversightOverdue.test.tsx` timing flake); code-review
  F-1 fixed/verified, F-3..F-9 carried as advisory.

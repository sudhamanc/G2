# Security Code Review — add-project-management-core

Reviewer: security-reviewer · Mode: code (fast-track: full threat model +
security review post-build) · Date: 2026-12-08

Reviewed against `factory/threat-model.md` (full STRIDE, T1–T18) and
AGENTS.md §8.6. Scope: `services/project-management/src/**` (all 14 modules),
`infra/lib/project-management-stack.ts`, the additive
`infra/lib/party-account-stack.ts` readPartyData pin,
`contracts/openapi/project-management.yaml`, `contracts/asyncapi/project-management.yaml`,
the test suite (198 service + 209 infra tests, reported green).

## Verdict: **PASS** (minor-only findings, listed below; no blocker/major)

## Findings

| id | severity | file:line | finding | fix guidance | owner |
|---|---|---|---|---|---|
| S-1 | minor | `services/project-management/src/project_management/projection.py:404-410` | `apply_jeopardy` persists the raw external `signal.reason` string on `project_order_item.jeopardy_reason`. It is **not** exposed by any API (the milestone `jeopardyReason` is recomputed and names only the item id; order items are not a resource), so there is no disclosure path today — but an unvalidated external string is stored verbatim and a future surface that exposes item-level reasons would inherit it. | When orchestration (skeleton #6) lands, either cap/normalize the stored reason (e.g. truncate + strip control chars) or keep it strictly internal; add a test pinning that item-level reasons never reach an API/event. | backend-developer |
| S-2 | minor | `services/project-management/src/project_management/writes.py:167-171` | `_actor()` falls back to `"anonymous"` when `current_caller()` is None. Unreachable today (auth is required-by-default on all six commands), but if auth were ever relaxed the transitions log would silently attribute writes to "anonymous" instead of failing. | Prefer raising (or returning a 401-shaped error) when no caller is present, so the audit trail can never be silently anonymous. | backend-developer |
| S-3 | minor | `services/project-management/src/project_management/consumer.py:87-95` | `_dedupe_table()` falls back to a hard-coded `"galaxy-event-dedupe"` name when neither `EVENT_DEDUPE_TABLE_NAME` nor `GALAXY_DEDUPE_TABLE` is set. Fail-closed in practice (the consumer's IAM is scoped to the real table, so a wrong name → AccessDenied → transient → DLQ), but a misconfigured env would target a guessed table rather than failing fast at startup. | Fail fast at module load when the dedupe table env var is missing (the stack always sets it), or drop the hard-coded fallback. | backend-developer |

No blocker or major findings. The three minors are informational for the
record; none blocks archive.

## Threat-model mitigations verified

| Threat | Mitigation | Verified | How |
|---|---|---|---|
| T1 IDOR / cross-customer read-write | Cedar per-item + collection row-filter; 403 with no data | **Yes** | `reads.py` (`_authorize_collection`, `authorize_item`, `_collection_row_filter`, `_subresource_project_ids` — sub-resource filter on an unassigned project is 403, no existence leak); `writes.py` (`_authorize_write` on all 6 commands, payload customer for create); tests `test_unassigned_customer_is_refused_no_data`, `test_pm_collection_is_row_filtered_to_assigned_customers`, `test_subresource_unassigned_project_is_refused`, `test_create_for_unassigned_customer_is_refused_no_row` |
| T2 fail-open on VP outage | Fail-closed 503 | **Yes** | Delivered `galaxy_common.policy.authorize` (explicit ALLOW only, no retry, `denied`/`failed` audit); all 16 handlers gated; `GALAXY_POLICY_FORCE_FAIL` never set by the stack |
| T3 mass assignment | Closed models + pinned patchable sets + `fields=` allow-list | **Yes** | `extra="forbid"` on all six payload models; `validate_patch_keys` names the offender; `parse_fields` rejects unknown attributes (post-query projection, never SQL); contract `additionalProperties: false` ×6 |
| T4 injection | Parameterized SQL + UUID/quote guards + bounded paging | **Yes** | `repository.py` fully parameterized (the two f-strings interpolate fixed column tuples); `uuid_or_404` before any query; `parse_paging` bounds; `order_client` refuses non-UUID ids; `party_client` `quote(safe='')`; grep for f-string/concat SQL clean |
| T5 untrusted event content | Trigger-only + M2M read-back + dedupe-before-effect | **Yes** | `consumer._process` claims `(consumer, eventId)` before any side effect; `projection.ensure_project`/`refresh_rollup` read the current order first; malformed envelope → permanent ack |
| T6 forward-seam trust | Pinned payload validation + recompute from rows | **Yes** | `domain.validate_jeopardy_payload`; `domain.milestone_jeopardy` recomputes (reason names only the item id); `apply_jeopardy` never trusts the raw signal for the milestone. Residual: raw reason stored on the item row (S-1, minor) |
| T7 secrets leakage | Secret-path-scoped IAM + `assert_no_secrets` + no logging | **Yes** | `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` clean over `services/project-management` + the stack; `m2m.py` error path names only the exception type; `OutboxWriter` runs `assert_no_secrets` before the row; correlation id substituted, never echoed |
| T8 publish spoofing | Named-Client publish binding + `sourceComponent` condition | **Yes** | `projectManagementPublishBinding` (`permit(principal == Client::<id>, …) when { context.sourceComponent == "project-management" }`); `adminFullAccess` requires `principal is User` |
| T9 double-apply / replay | Dedupe + idempotent projection + post-commit outbox + conditional mark | **Yes** | `_claim_or_skip` (conditional PutItem, released on transient); `run_transaction` bounded lost-race retry; outbox rows returned by the work fn, published post-commit; `mark_outbox_published` conditional |
| T10 state-machine bypass | In-transaction validation + guarded update + server-side transitions | **Yes** | `validate_ra_transition`/`validate_task_transition`; `guarded_status_update` (`WHERE status = %s`) + re-validate on concurrent move; `transition_entry` built from the authenticated principal; tests `test_terminal_status_patch_is_409`, `test_task_terminal_status_patch_is_409` |
| T11 IAM least privilege | Per-function scoped policies; cdk-nag clean | **Yes** | Router: DSQL + `IsAuthorized` (store ARN) + idempotency table + secret path; consumer: DSQL + dedupe GetItem/PutItem + secret path + queue/DLQ consume, **no** `IsAuthorized`; migration CR: DSQL only; hub-registration CR: secret path only; `npx cdk synth Galaxy-dev-ProjectManagement` clean (APIG4/SQS4/L1/IAM4/IAM5 acknowledged with written reasons) |
| T12 #7 boundary | Exactly 16 contracted ops | **Yes** | `router._match_handler` matches only the 5 contracted resources; no appointment/report route; anything else → TMF 404 |
| T13 phantom project | party-account resolution (D12) | **Yes** | `_customer_reference` extracts the relatedParty id; `party_client.resolve_customer` resolves it; 404/409/5xx/timeout → transient 503 → DLQ; canonical `externalId` + `name` attribute the project; tests `test_unregistered_customer_is_transient_never_a_phantom_project`, `test_customer_is_resolved_through_party_account`, `test_every_failure_status_is_transient` |
| T14 readPartyData grant | Named-Client pin, readPartyData only | **Yes** | `party-account-stack.ts` `ProjectManagementResolveReferenceClient` — `permit(principal == Client::<project-management m2m>, action == "readPartyData", resource)`; no wildcard, no other action; pinned by `infra/test/party-account-stack.test.ts` |
| T15 M2M secret hygiene | Secret never logged/cached/returned | **Yes** | `m2m.py` (Secrets Manager read at run time, in-memory token cache 55 min, error names only the exception type); hub-registration handler same hygiene; `test_m2m.py` covers missing-env / exchange-failure / no-token cases; no API returns any token or secret |
| T16 correlation echo | Substitution, never echo | **Yes** | `resolve_correlation_id` substitutes; router 404 path carries the substituted id; no `maxLength` on the header (m-0139 lesson applied) |
| T17 queue injection | EventBridge-only + same-account + TLS | **Yes** | Delivery-queue resource policy (`events.amazonaws.com`, `aws:SourceAccount`, `aws:SecureTransport`) + explicit non-TLS Deny; DLQ internal (acknowledged) |
| T18 bus over-reach | Hub-gated bus + pinned payload branch | **Yes** | Bus writable only via the hub publish boundary (ADR-0001, Cedar); consumer validates the pinned shape before applying; residual accepted (inert forward seam) |

## Scans run

- `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` over
  `services/project-management` + `infra/lib/project-management-stack.ts` —
  **clean** (one false positive: `if not token:` in `m2m.py`).
- `uvx pip-audit` (services/project-management) — **No known vulnerabilities**.
- `npm audit --omit=dev` (repo) — **found 0 vulnerabilities**.
- `npx cdk synth Galaxy-dev-ProjectManagement` — **clean** (no cdk-nag errors;
  the five documented acknowledgments carry written reasons).
- No `eval`/`exec`/`subprocess`/`pickle`/`yaml.load` in the service source.
- No frontend in this change (no localStorage/CSP/`dangerouslySetInnerHTML`
  surface); no agents/MCP (no tool-allowlist surface); no inbound callbacks
  (no callback-auth surface).

## Notes (non-findings)

- The API audience includes the component M2M client, but every Cedar permit
  for `readProjectData`/`manageProjectData` requires `principal is User`, so
  M2M tokens authenticate and are then denied — fail-closed, no data path.
- The 404-vs-403 existence oracle on direct-item reads is inherent to the
  decided error model (§9) and uuid-keyed; accepted residual (threat model §5).

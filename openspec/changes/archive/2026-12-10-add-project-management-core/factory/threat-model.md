# Threat Model — add-project-management-core (FULL STRIDE, post-build)

> Supersedes the lean pre-build sketch (T1–T12), which is retained as the
> threat inventory this full model expands and verifies. Produced post-build
> per the fast-track decision; the security code review of the delivered build
> is `factory/review-security.md`.

Inputs: `design.md` (D1–D12, §5 scoping, §7 security/IAM), `proposal.md`,
spec delta (`specs/project-management/spec.md`), the delivered
party-account / identity-access / event-hub patterns (ICA-09/ICA-12, AR-1,
ADR-0001/0003/0004/0015), and the delivered build
(`services/project-management/`, `infra/lib/project-management-stack.ts`,
`infra/lib/party-account-stack.ts` readPartyData pin).

---

## 1. Assets and data classification

| Asset | Class | Where | Notes |
|---|---|---|---|
| Project / site / milestone / order-link data | internal | `project_customer_project`, `project_site`, `project_order`, `project_order_site`, `project_order_item`, `project_milestone` (DSQL) | Customer program structure; order ids and states |
| RAID item + task content (title, description, owner, transitions incl. `by` principal) | **confidential** — can be sensitive | `project_ra_item`, `project_task` | Never logged in full; event payloads carry ids + statuses only |
| M2M client secret | **secret** | Secrets Manager `galaxy/dev/project-management/m2m-client-secret` only | Read at run time by `m2m.py` (API + consumer) and the hub-registration CR; never an env var, never logged |
| PM→customer assignment | confidential (read, not owned) | party-account `identity_customer_assignment` | The scoping source of truth; read at decision time by the policy helper and the row-filter |
| The five `galaxy.project-management.*` events | internal | `project_outbox` → hub → bus | Ids + states; `assert_no_secrets` before the row write |
| Customer canonical external id + name | internal | resolved via party-account (D12) | Never invented from the order's raw `relatedParty` id |
| Idempotency / dedupe claims | internal | shared `galaxy-idempotency` + event-dedupe (DynamoDB) | Principal-scoped keys; TTL'd |

## 2. Trust boundaries and entry points

1. **REST API** — `/tmf-api/projectManagement/v5`, 16 ops, untrusted users
   (PM, order-ops, admin) over Cognito JWT. Handler-side auth (no gateway
   authorizer — the acknowledged APIG4 decision); every per-route `tmf_handler`
   authenticates required-by-default, then Cedar-gates. Unmatched routes get a
   TMF 404 that addresses no protected data.
2. **Event consumer** (SQS ESM, `ReportBatchItemFailures`, batch 10) —
   consumes the product-ordering event family + the (undelivered) orchestration
   jeopardy forward seam. **Events are triggers, not data sources** (ADR-0015):
   every trigger re-reads the current order over M2M before any write. The
   queue policy (EventBridge-only `SendMessage`, same account, TLS) is the
   authorization boundary for the async entry (AR-1 — no Cedar step on the
   consumer; the consumer's own downstream reads are Cedar-gated at
   product-ordering and party-account).
3. **Outbound** — product-ordering read (fixed `PRODUCT_ORDERING_BASE_URL`),
   party-account resolution (fixed `PARTY_ACCOUNT_BASE_URL`), hub publish
   (fixed `GALAXY_HUB_PUBLISH_URL`). **No caller-supplied URL anywhere** — no
   SSRF surface by construction.
4. **Deploy-time custom resources** — DSQL migrations (DSQL connect only) and
   hub listener registration (M2M secret read only; calls the hub HTTPS
   endpoint). Both least-privilege scoped.
5. **No inbound callbacks, no durable executions, no agents/MCP, no UI** in
   this change (#7, #13, #20–23 own those seams; the #7 boundary is hard —
   exactly the 16 contracted ops, no appointment/report resource).

## 3. STRIDE table

| # | Threat | STRIDE | Affected element | Likelihood / impact | Required mitigation | Design covers? | Verified in build? |
|---|---|---|---|---|---|---|---|
| T1 | **IDOR / cross-customer read-write** — PM reads/writes an unassigned customer's project, site, milestone, RAID or task (direct id or collection filter) | I, S | All 16 ops | Medium / High | Cedar `readProjectData`/`manageProjectData` via the delivered `policy.authorize` helper; collection = one decision + row-filter `WHERE customer_external_id = ANY(%s)`; direct item = per-item decision with `target_customer`; PM filter on unassigned customer → 403; 403 returns **no item data** (D8, §5) | Yes — D8, §5 | Yes — `reads.py` (`_authorize_collection`, `authorize_item`, `_collection_row_filter`, `_subresource_project_ids`), `writes.py` (`_authorize_write` on all 6 commands); tests `test_unassigned_customer_is_refused_no_data`, `test_pm_collection_is_row_filtered_to_assigned_customers`, `test_subresource_unassigned_project_is_refused`, `test_create_for_unassigned_customer_is_refused_no_row` |
| T2 | **Authorization bypass / fail-open** — VP outage or a missing check lets a request through | S, E | All 16 ops | Low / High | Fail closed: VP unavailable → 503 `PolicyServiceUnavailable`, never access; every op gated; `denied`/`failed` audit entries (D8, §7, §9) | Yes | Yes — delivered `galaxy_common.policy.authorize` fails closed (explicit ALLOW only, no retry, audited); all 16 handlers call it; `GALAXY_POLICY_FORCE_FAIL` never set by the stack |
| T3 | **Mass assignment** — PATCH sets `id`/`customerExternalId`/`source`/`externalId`/`transitions`; unknown `fields=` smuggled | T | create/patch payloads, `fields=` | Medium / Medium | Closed Pydantic models (`extra="forbid"`) + `validate_patch_keys` naming the offender; patchable sets pinned per resource; non-patchable → 400; `fields=` allow-list per schema, unknown → 400, post-query projection only (never SQL text) (§1) | Yes | Yes — `writes.py` models, `domain.py` patchable frozensets, `reads.parse_fields`; contract `additionalProperties: false` on all six payload schemas; tests `test_non_patchable_field_is_rejected`, `test_task_non_patchable_field_is_rejected` |
| T4 | **Injection** via filters / `fields=` / paging / `{id}` / order ids | T | SQL, outbound URLs | Medium / High | Parameterized SQL only (assigned-customer keys bound as `ANY(%s)` params); `{id}` UUID-validated before any query; paging bounded (offset ≥ 0, limit ≤ 1000); order id UUID-validated before URL build; party external id `quote(safe='')` before URL build; no f-string/concat SQL (the two f-strings interpolate fixed column tuples only) (§2, §5) | Yes | Yes — `repository.py` fully parameterized; `reads.uuid_or_404`, `parse_paging`; `order_client.get_order` UUID guard; `party_client` quoting; grep clean |
| T5 | **Untrusted event content** — forged/stale/out-of-order product-ordering event or hostile `place[]`/`relatedParty` poisons the projection | S, T, D | consumer, projection | Medium / High | Event is trigger only: re-read current order over M2M before writing; dedupe on `detail.data.eventId` **before** any side effect; idempotent find-or-create + re-derive (redelivery/DLQ-redrive effect-free); malformed envelope → permanent ack, no partial write; consumer makes no Cedar call (queue policy is the boundary, AR-1) (D3, §3) | Yes | Yes — `consumer.py` (dedupe claim before branch), `projection.ensure_project` (read-back first); tests `test_duplicate_event_is_acked_without_reapplying`, `test_malformed_envelope_is_permanent_ack` |
| T6 | **Forward-seam trust** — the jeopardy signal is an unvalidated external input | T | `apply_jeopardy`, milestone roll-up | Low (inert until orchestration) / Medium | Validate the pinned payload shape (`orderId/orderItemId/jeopardy/reason/at`) before applying; roll-up **recomputes from projection rows**, never trusts a raw signal; milestone jeopardy reason names only the item id; inert until a real producer exists (D5, §3) | Yes | Yes — `domain.validate_jeopardy_payload`, `domain.milestone_jeopardy` (recompute); `projection.apply_jeopardy` recomputes from rows; tests `test_malformed_jeopardy_payload_is_permanent_ack`, `test_jeopardy_signal_is_applied`. Note: the raw `reason` string is persisted on the item row (not API-exposed) — minor, see review S-1 |
| T7 | **Secrets leakage** — M2M secret or PII in code, env, logs, events, outbox payloads | I, S | m2m.py, events, logs | Low / High | Secret only in Secrets Manager, `GetSecretValue` scoped to the secret path on all three functions; `assert_no_secrets` on every outbox envelope before the row write; outbox payloads carry ids + states only; RAID/task content never logged in full; `X-Correlation-Id` substituted, never echoed/logged raw (§7, §8) | Yes | Yes — `git grep` secret scan clean over `services/project-management` + the stack; `m2m.py` error path names only the exception type; `events.py` via `OutboxWriter` (`assert_no_secrets`); `router.py` correlation substitution |
| T8 | **Event spoofing / publish abuse** — another client publishes as project-management | S | hub publish boundary | Low / High | Dedicated M2M client bound to `sourceComponent == "project-management"` in the Cedar publish policy; other Clients denied; admin blanket permit requires `principal is User` so it never covers M2M (§5) | Yes | Yes — `projectManagementPublishBinding` (named-Client, `sourceComponent` condition); `adminFullAccess` unchanged |
| T9 | **Double-apply / replay** — sweeper republish or DLQ redrive duplicates projection rows or events | R, D | consumer, outbox | Medium / Medium | Dedupe table `(consumer, eventId)` + idempotent projection (T5); outbox rows returned by the work fn and published post-commit only (aborted txn rows never publish); `published_at` conditional update; consumers dedupe downstream (§2, D10) | Yes | Yes — `consumer._claim_or_skip` (conditional PutItem, claim released on transient failure), `projection.run_transaction` (bounded lost-race retry), `events.publish_rows` + `repository.mark_outbox_published` (conditional) |
| T10 | **State-machine bypass** — RAID/task reopened from a terminal status, or transition log forged | T, S | raItem/projectTask patches | Low / Medium | `status` transition validated against the state machine inside the transaction (terminal → 409); `transitions` log appended server-side (`{from,to,at,by}` from the authenticated principal), never accepted from the payload; guarded `UPDATE … WHERE status = %s` (§1, D9) | Yes | Yes — `domain.validate_ra_transition`/`validate_task_transition`, `writes` guarded update + re-validate on concurrent move, `domain.transition_entry` server-side; tests `test_terminal_status_patch_is_409`, `test_task_terminal_status_patch_is_409` |
| T11 | **Least-privilege IAM drift** — consumer or router granted more than needed | E | stack IAM | Low / High | Per-function policies per §7: router = DSQL + `IsAuthorized:GalaxyIdentity` + idempotency table + secret path; consumer = DSQL + dedupe table + secret path + queue/DLQ only, **no** `IsAuthorized`; migration CR = DSQL only; hub-registration CR = secret path only; `cdk-nag` clean; tags per §7 | Yes | Yes — `project-management-stack.ts` policyStatements per function; `cdk synth Galaxy-dev-ProjectManagement` clean (no cdk-nag errors; acknowledged APIG4/SQS4/L1/IAM4/IAM5 with written reasons) |
| T12 | **#7 boundary leak** — appointments/reports surface shipped partially and insecurely | — | router dispatch | Low / Medium | No appointment or report resource in the contract; the build ships exactly the 16 contracted ops — no extra routes "for later" (§ Non-Goals) | Yes | Yes — `router._match_handler` matches only the 5 contracted resources; anything else → TMF 404 |
| T13 | **Phantom project / silent mis-scoping** — project attributed to the order's raw `relatedParty` id (an unvalidated external reference), creating a project no PM is assigned to | T, S | consumer customer resolution | Medium / High | Resolve the relatedParty external id through party-account `resolveReferenceByExternalId` (D12); use the resolved `Customer`'s canonical `externalId` + `name`; 404/409/5xx/timeout → transient → redelivery → DLQ, **never a phantom project** (§3 step 2) | Yes (D12, build-1 rework) | Yes — `projection._customer_reference` + `party_client.resolve_customer`; tests `test_unregistered_customer_is_transient_never_a_phantom_project`, `test_customer_is_resolved_through_party_account` |
| T14 | **Resolution grant over-broad** — the consumer's `readPartyData` call granted to any Client, or to the wrong action | E | party-account Cedar policy set | Low / High | Additive **named-Client** permit pinning the project-management M2M client id, `readPartyData` only — never a blanket `principal is Client` (TM-PA-01 pattern, §7) | Yes | Yes — `party-account-stack.ts` `ProjectManagementResolveReferenceClient` (`permit(principal == Client::<id>, action == "readPartyData", resource)`); test `projectManagementResolveReferenceClient is the SECOND NAMED-Client permit … no wildcard` |
| T15 | **M2M token/secret exposure** — secret logged, cached, echoed or returned by any API | I | m2m.py, hub-registration CR | Low / High | Secret read from Secrets Manager at run time; token cached in memory only (55 min); error paths name only the exception type (the request body carries the secret — never echoed); no API returns any token or secret | Yes | Yes — `m2m.py`, hub-registration handler (same hygiene); `test_m2m.py` (missing-env, exchange-failure, no-access-token cases) |
| T16 | **Correlation-id echo / log injection** — a hostile `X-Correlation-Id` echoed back or logged raw | T | router, consumer logs | Low / Low | `resolve_correlation_id` **substitutes** a fresh id for a malformed value (never echoes); contract declares no `maxLength` on the header (m-0139 lesson) | Yes | Yes — `router.py` 404 path + delivered `tmf_handler`; consumer logs the envelope's correlation id only |
| T17 | **Queue injection** — a principal other than EventBridge writes to the delivery queue | S | delivery queue | Low / High | Queue resource policy: `sqs:SendMessage` only from `events.amazonaws.com`, `aws:SourceAccount` = this account, `aws:SecureTransport` true; explicit Deny of non-TLS (SQS4); DLQ internal-only (acknowledged) | Yes | Yes — `project-management-stack.ts` queue policy + deny statement |
| T18 | **Consumer over-reach on the bus** — a non-product-ordering event with a valid pinned shape applied as jeopardy | T | consumer branch | Low / Low (bus is hub-gated, Cedar publish) | The bus is writable only through the hub publish boundary (ADR-0001, Cedar-gated); the consumer branches on the pinned payload and validates shape before applying; the queue only receives `component=product-ordering` registrations | Yes | Yes — `consumer._process` branch + `domain.validate_jeopardy_payload`; residual risk accepted (forward seam, inert until orchestration) |

## 4. Galaxy-specific checks

- **SSRF:** none by construction — no caller-supplied URL is fetched; the only
  outbound hosts are fixed stack-config values (`PRODUCT_ORDERING_BASE_URL`,
  `PARTY_ACCOUNT_BASE_URL`, `GALAXY_HUB_PUBLISH_URL`, the Cognito token
  endpoint). Both clients validate the base URL is an absolute http(s) URL at
  construction and refuse non-UUID order ids / unquoted external ids before
  URL build. The build added no URL from request/event data. **Verified.**
- **Callback spoofing:** no inbound callbacks in this change. If build adds
  one, it needs HMAC/OAuth + replay protection and a new threat-model entry.
  **Verified (none present).**
- **IDOR:** enforced by Cedar per §3 T1 — a PM gets 403 with **no data** for
  an unassigned customer's item on all 16 ops; collection reads row-filter;
  VP outage is a fail-closed 503. **Verified.**
- **Prompt injection / agent tool overreach:** N/A now (no agents, #13). The
  contract stays TMF-conformant so the future Gateway tool surface inherits
  these controls; the future project-status agent must treat this API's
  outputs and event payloads as untrusted. **Verified (no agent surface).**
- **Secrets in durable step results / logs / events:** no durable executions
  (D11); `assert_no_secrets` on every outbox envelope; secret scan clean.
  **Verified.**
- **Mass assignment in TMF PATCH:** closed models + pinned patchable sets +
  server-side transitions. **Verified.**
- **DLQ replay safety (idempotency):** dedupe-before-side-effect + idempotent
  find-or-create + post-commit outbox publish + conditional publish mark.
  **Verified.**
- **Correlation:** `correlationid` on every event; `orderid` where an order
  tie exists; `X-Correlation-Id` substituted, never echoed. **Verified.**

## 5. Residual risks (accepted)

1. **Raw jeopardy `reason` persisted** on `project_order_item.jeopardy_reason`
   (an external string). Not exposed by any API (the milestone reason is
   recomputed and names only the item id; order items are not a resource).
   Minor — see `review-security.md` S-1.
2. **404-vs-403 existence oracle** on direct-item reads (a non-existent id is
   404, an existing-but-unassigned one is 403). Inherent to the decided design
   (§9 error model); uuid ids make enumeration impractical. Accepted.
3. **Jeopardy forward seam is inert** until orchestration (skeleton #6)
   publishes; the consumer-side shape is pinned in the AsyncAPI contract.
   Accepted by design (D5).
4. **M2M tokens are accepted on the API audience** but Cedar denies every
   `readProjectData`/`manageProjectData` decision for Client principals
   (permits require `principal is User`) — fail-closed, no data path. Accepted.

## 6. Post-build verification summary

Full STRIDE table above; `git grep` secret scan clean; `pip-audit` and
`npm audit --omit=dev` clean (0 vulnerabilities); `npx cdk synth
Galaxy-dev-ProjectManagement` clean (cdk-nag, with the five documented
acknowledgments); real-Cedar verification cases (assigned PM allowed,
unassigned PM 403 no-data, non-order-ops write denied, M2M publish allowed,
other Clients denied, project-management readPartyData pin) are pinned by the
stack tests. Detail in `factory/review-security.md`.

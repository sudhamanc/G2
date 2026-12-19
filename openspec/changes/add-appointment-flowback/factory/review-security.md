# Security review: add-appointment-flowback (code stage)

- **Stage:** review-security · **Reviewer:** security-reviewer · **Date:** 2026-12-19
- **Mode:** code — reviewed the delivered implementation (backend build groups 1–7 @ `32b0eb02`, infra group 8 @ `65d3aa70`; HEAD at review `038c6102`, no service-code change to the three changed packages between the two — test-report verified) against `factory/threat-model.md` (PASS, minor-only) and AGENTS.md §7/§8.6.
- **Inputs:** proposal.md, specs/{integration-hub,project-management}/spec.md, design.md (HLD + LLD), factory/threat-model.md, factory/test-report.md (PASS), contracts/openapi/integration-hub.yaml (v1.2.0), contracts/asyncapi/integration-hub.yaml (new), contracts/openapi/project-management.yaml (v1.4.0), board m-2011 (test-engineer review-request, answered in-thread m-2189), m-1756/m-1757/m-1758/m-1759 (threat-model carry-forwards).
- **Verdict: PASS** — no blocker, no major. The four threat-model minors are resolved or carried: tm-2/tm-3/tm-4 verified fixed and closed in-thread (m-2186/m-2187/m-2188); tm-1 (product-analyst, ADDED requirement for the D8 refusal) remains open, deferred to archive per the factory's plan-stage decision — a traceability bookkeeping item, not a security defect.

## 1. Verdict rationale

Every threat-model mitigation required at build time is verified **in the delivered code**, not just in tests: ingress authentication (shared `verify_inbound`, one implementation two routes), hub-as-producer source binding (boundary-enforced `urn:galaxy:integration-hub` + Cedar permit on the dedicated publisher client), exactly-once dedupe (transactional triple + outbox + consumer `eventId`), lifecycle forward-only + D8 mutation refusal, unchanged scoping, secrets handling (`assert_no_secrets`, hash-only audit, no full-payload logs), SSRF (no new surface; OAuth leg through the delivered pinned guard), DLQ replay safety, and durable-wait isolation (the route never touches the correlation store). Parameterized SQL throughout; `cdk synth` exit 0 with cdk-nag `AwsSolutionsChecks` active; dependency audits clean. No new attack surface beyond the enumerated ingress; no secrets, PII or customer data in logs, events, audit rows or step results (no durable steps exist in this change).

## 2. Focus-area verification (delivered code)

### 2.1 Hub notification ingress authentication (S-1 / S-5 / T-1)

**Verified — one shared implementation, two routes.** `receiver.verify_inbound` (receiver.py:67-95) dispatches on the entry's `callback.verification`:

- **HMAC leg** (`_verify_hmac`, receiver.py:98-126): canonical string `"<X-Galaxy-Timestamp>.<raw body>"` (receiver.py:123), `hmac.compare_digest` constant-time compare (receiver.py:125), **absolute** 5-minute replay window — `abs(time.time() - ts) > REPLAY_WINDOW_S` (receiver.py:116), so future stamps are rejected too; missing/malformed headers, mismatch, stale timestamp and a missing `secretArn` all raise the delivered `401 InvalidSignature`. The secret is fetched from Secrets Manager by the registry-ARN-scoped path (delivered namespace validation, registry.py:269-291).
- **OAuth leg** (`_verify_oauth_bearer`, receiver.py:137-190): bearer verified against the entry's `callback.tokenUrl`, **pinned to the registered host** (`ssrf.validate_url(..., registered_host=base_host)`, receiver.py:162-164) and fetched through the SSRF guard (`PinnedHttpClient`); `SsrfBlockedError` → 401. **No JWT/user-token fallback path exists** (TM-IH-03).
- **No verification configured → 401** (fail closed, receiver.py:90-95).

The notifications route (`notifications.receive_notification`, step 3, notifications.py:514) calls the **same** helper the callback receiver calls (receiver.py:217) — no second auth implementation. Verification precedes mapping, transaction and publish (the ordered pipeline, notifications.py docstring steps 1–8). The route is `tmf_handler(exempt=True)` (router.py:802-804) for the same reviewed reason as the callback receiver (router.py:792-797): the route **is** authenticated — by per-entry HMAC or OAuth bearer, inside the core — never by user tokens. The contract's security schemes (`callbackSignature`/`callbackTimestamp`/`callbackOAuth`, integration-hub.yaml:1963-1967) match.

Ordering note (delivered pattern, accepted): the system lookup (404) runs **before** authentication — the same lookup-before-auth ordering as the callback receiver, bounded by API Gateway throttling (the notifications route carries no per-route throttle — the documented tm-2 posture, §4). The 404 discloses only registry-entry existence, the delivered receiver's behavior.

### 2.2 The accept transaction (S-2 / D4 / I-1 / I-2 / D-1)

**Verified — no TOCTOU, secrets fail closed, raw body never stored.**

- **Dedupe triple, no TOCTOU:** `_ingest` (notifications.py:286-346) runs **one OCC-retried DSQL transaction** inserting the `hub_outbox` row (via the delivered `OutboxWriter`) **plus** the `hub_notification` accepted row. The unique key `(system_id, external_ref, notification_id)` (migration 0018, `CREATE UNIQUE INDEX ASYNC`) is enforced **at commit** by DSQL — a concurrent re-delivery cannot slip between check and insert; the loser's transaction rolls back whole (the outbox row rolls back with it — no orphan) and takes the dedupe-hit branch. `_is_unique_violation` (notifications.py:280-283) detects SQLSTATE 23505 (the real psycopg error and the test fake's equivalent).
- **Dedupe-hit branch** (notifications.py:349-411): point-reads the winning row → the linked outbox row; if `published_at IS NULL`, one best-effort republish through the same publisher path + conditional mark; every failure absorbed (the sweeper republishes regardless). Responds `200 duplicate` **unconditionally** — a 5xx here would push the external system into a retry loop against a committed fact.
- **Audit row:** `hub_notification` stores `payload_hash` (SHA-256 of the raw body, notifications.py:178-182) + `correlation_id` + the closed outcome set — **never the body** (migration 0017; threat-model I-3). Rejected rows carry NULL refs (unique semantics treat NULLs as distinct — every rejected delivery stays visible, notifications.py:193-229).
- **Outbox + secrets:** `OutboxWriter.write` (events.py:288-330) builds the envelope, runs `assert_no_secrets` over the **full envelope** (not just `data`) **before** any row is written (fail closed), then inserts with parameterized values (the table name is validated in `__init__`, never user input). The **raw vendor body never enters the envelope**: `_mapped_to_event` (notifications.py:232-260) builds the body solely from the closed-model fields.
- **256 KB bound:** `MAX_BODY_BYTES` checked **before** any JSONata evaluation (notifications.py:516-522, step 4 before step 5) → `400 PayloadTooLarge`. API Gateway payload limit is the backstop.

### 2.3 The PM flowback (T-2 / T-3 / T-4 / E-2 / D6 / D7 / D8)

**Verified — D8 guard, mass-assignment proof, resolution + match-first ingestion.**

- **D8 409 native-mutation guard** (appointments.py, `patch_appointment`): the guard sits **after** the Cedar `manageProjectData` decision and **before** any transaction opens — probe-read of the committed row, `source == "external"` → `409 StateConflict` naming the system + reference, commits nothing, publishes no event. The probe is sound because **`source` is immutable for the row's lifetime**: no UPDATE path touches the source columns (`_PATCH_APPOINTMENT`, repository.py:1315-1320, sets category/description/window/place/party/entity only; the transition UPDATEs set status/transitions only; `source` is absent from `_PATCHABLE_COLUMNS`). The appointment resource has **no cancel/delete route** (router.py:171-179 — list/create/get/patch only), so PATCH is the entire native mutation surface and the guard covers it. Pinned by guard `test_native_patch_on_an_external_record_is_refused_409` (409, message names system + ref, record unchanged, zero events) + `test_native_patch_on_a_native_record_is_unchanged` (the delivered native path bit-for-bit).
- **tm-3 mass-assignment proof:** `APPOINTMENT_PATCHABLE` (appointments.py:119-129) is a **closed** frozenset that does **not** include `source`/`sourceSystemId`/`sourceExternalRef`; `validate_patch_keys` (appointments.py:248-253) 400s naming the key; the `AppointmentPatch` model is `extra="forbid"`. A merge-patch body carrying `source: "external"` on a **native** record → 400, row unchanged. Pinned by `test_source_fields_cannot_be_set_via_merge_patch` (parameterized over all three fields). External records are refused by D8 regardless.
- **Consumer resolution + match-first** (flowback_consumer.py): `projectRef` is uuid-validated then resolved by parameterized `get_project_by_id` (flowback_consumer.py:219-227); `siteRef` is verified **to belong to the project** via `get_site_by_code(conn, customer_project_id=…, site_code=…)` (flowback_consumer.py:303-321, the delivered `validate_site_for_project` rule) — unresolvable → `project_flowback_rejection` row (closed reason code + correlation id) + ack, nothing created. Match-first: `find_appointment_by_source` by `(source_system_id, source_external_ref)` **inside the transaction** (flowback_consumer.py:327-329; the unique index 0118 is the backstop, not the mechanism). The pure policy (`flowback.apply_notification`) re-validates against the row **as re-read at OCC-retry time** — a stale notification's rejection is permanent (re-derived from committed state), and a concurrent application converges on the no-op branch.
- **Forward-only lifecycle (T-2):** `_FLOWBACK_TRANSITIONS` (flowback.py:84-90) is forward-only; terminal states accept no state change (no resurrection) and no reschedule (`terminal-reschedule-not-allowed`); create-with-terminal-initial-state is refused (`initial-state-not-allowed`; only `initialized`/`confirmed` are allowed initial states, flowback.py:92-93). Every rejection: record UNCHANGED, audit row in the **same transaction**, no event published. The closed reason set is enumerated (flowback.py:95-101).
- **Announcements (D9):** the create event exactly once (first successful ingestion) and one state-change event per applied state change, via the **same** delivered spec builders the native path uses (`events.write_appointment_create_event` / `write_appointment_state_change_event`), into `project_outbox` **inside the same transaction**; the inbound event's `correlationid` is carried (the processing runs under `use_correlation(inbound)`). Applied reschedules and rejected flowbacks publish nothing.
- **DLQ replay safety:** consumer `eventId` dedupe claim (conditional PutItem, 7-day TTL, claim **released** on transient failure before raising — flowback_consumer.py:172-203, 583-635); the unique `event_id` index on `project_flowback_rejection` (0120) refuses a second rejection row for a redrive past the TTL (caught as the duplicate ack, flowback_consumer.py:489-523). Rejections are permanent-acked, never retried into a double effect.

### 2.4 Hub event production (S-3 / S-4 / E-1)

**Verified — boundary-enforced source, no orderid, correlation propagation.**

- **Source:** `build_envelope` sets `source = urn:galaxy:<component>` (events.py:117); the hub's `EventSpec` carries `component = "integration-hub"` (notifications.py:87, 271-277) → `urn:galaxy:integration-hub`. The publish boundary enforces `SOURCE_RE = ^urn:galaxy:[a-z0-9-]+$` (publish.py:83) and the Cedar `publishEvent` decision is bound to the claimed `sourceComponent` (publish.py:293) — a component can only publish as its own source.
- **Cedar permit:** `name/integrationHubPublishBinding` (integration-hub-stack.ts, commit 65d3aa70) permits **only** the hub's dedicated publisher client (`Client::"<integrationHubPublisherClientId>"`) with `context.sourceComponent == "integration-hub"`. The delivered `adminFullAccess` blanket requires `principal is User` and never covers M2M. The permit is source-scoped, not event-type-scoped — the accepted residual (threat-model E-1), consistent with the delivered billing-bridge precedent; unknown hub types are inert at the consumer (deduped + logged, no behavior).
- **No orderid:** `EventSpec.order_id = None` (notifications.py:276) → `build_envelope` omits the `orderid` extension (events.py:122-123). The boundary's rule 4 (publish.py:179-184) requires `orderid` only on order-scoped event names (type contains `Order`) — the hub's two types do not. The asyncapi contract pins `no orderid` for both hub channels (integration-hub.yaml asyncapi:48).
- **Extensions + correlation:** `systemid` / `externalid` ride as component extensions merged **under** the platform-controlled keys (`build_envelope` setdefault merge, events.py:121-126); `correlationid` is the delivery's correlation id (the route's correlation step). The asyncapi contract requires `correlationid`/`systemid`/`externalid` and pins the `source`/`type` consts.
- **Publisher identity (m2m.py):** the client secret is read from Secrets Manager at run time (`GALAXY_M2M_SECRET_NAME`, default `galaxy/dev/integration-hub/m2m-client-secret` — never an env var value, never hard-coded); the client-credentials grant necessarily carries the secret in the request body; the failure path raises `RuntimeError` naming **only the exception type** (m2m.py:107-109 — never echoes the request); the success log is a fixed string carrying no value; the cached artifact is the access token (55-min, in-memory per warm environment), never the secret. Pinned by the new `test_m2m.py` suite (5 tests, 100% module coverage).

### 2.5 AGENTS.md §8.6 sweep

- **All authenticated:** the notifications route authenticates per-entry (HMAC/OAuth, §2.1); the management families are Cognito JWT + fail-closed Cedar (delivered); the seam is M2M + `hub_caller` gate (delivered); the flowback consumer's boundary is the IAM-only queue (bus rule source-prefix match → SQS; the consumer runs no JWT/Cedar step by design — ingestion makes no user-level decision, D11).
- **Input validation at every boundary:** the vendor payload is size-bounded → JSONata (data-only, time-limited, compile-validated — delivered) → the **closed** `NotificationMapped` model (`extra="forbid"`, per-kind rules, notifications.py:104-159) **before** the outbox row and any publish; the PM consumer re-validates with its own closed `FlowbackEventBody` model (defense in depth, flowback_consumer.py:127-164); the registry inbound declaration is `extra="forbid"` with a save-time direction check (registry.py `InboundNotificationConfig` / `_check_inbound_mapping`).
- **SSRF guard:** no new surface — the notification path makes **no outbound call** and fetches **no caller-supplied URL**; the only URL the route touches is the OAuth-leg `tokenUrl`, verified per call through the delivered pinned guard (private/loopback/link-local incl. `169.254.169.254` rejected, ssrf.py — delivered, re-confirmed).
- **Parameterized SQL:** every new statement is a fixed literal with `%s` parameters (hub repository `_INSERT_NOTIFICATION` / `_SELECT_NOTIFICATION_BY_TRIPLE` / `_SELECT_OUTBOX_BY_ID`; PM repository `_INSERT_FLOWBACK_APPOINTMENT` / `_SELECT_APPOINTMENT_BY_SOURCE` / `_INSERT_FLOWBACK_REJECTION` / `_SELECT_SITE_BY_CODE`; the outbox insert via the validated `insert_into` helper). No f-string/concatenated SQL. No `eval`/`exec`; the only templating reachable from untrusted input is the delivered sandboxed JSONata (data-only, time-limited).
- **Secrets:** `git grep` over the three changed packages — clean (no hardcoded secret/password/token values; the only matches are ARN references, secret-name constants and the delivered `secrets.py` guard comments). Secrets stay ARN-referenced (registry namespace + the one new component M2M secret); no secret in env vars (only client **id**, URL and secret **name**), logs, events, audit rows or step results (no durable steps exist).
- **cdk-nag:** `cdk synth` **exit 0** with `AwsSolutionsChecks` registered as a policy-validation plugin (galaxy.ts:59-60 — "Nag errors fail `cdk synth`"), covering the new IntegrationHub (Cedar policy, publisher-secret scope, notifications route) and ProjectManagement (flowback queue/DLQ/ESM/consumer, registration CR) resources. The one acknowledged suppression (`AwsSolutions-SQS4` on the flowback DLQ) carries a structural reason (internal queue; SSL-only enforcement on the EventBridge-facing surface).
- **Least-privilege IAM:** the flowback consumer role gets DSQL connect on the shared cluster, the dedupe table (5 verbs), the M2M publish-secret path and queue consume — **no** Cedar grant (ingestion makes no user-level decision), **no** direct bus write (publishes via the HTTP boundary). The hub router role's new `GetSecretValue` grant is confined to `galaxy/dev/integration-hub/m2m-client-secret*`. The queue resource policy enforces `aws:SecureTransport` + `aws:SourceAccount` for the EventBridge principal and DENYs non-TLS.
- **Frontend / agents:** no `apps/**` or `agents/**` files in either build commit — N/A (no token/localStorage/CSP surface, no MCP/agent work).

### 2.6 Dependency audits

- `npm audit --omit=dev --audit-level=high` → **0 vulnerabilities**.
- `pip-audit` over the exported no-dev dependency set (`uv export --no-emit-project --no-dev` → `pip-audit -r /dev/stdin --no-deps`) → **no known vulnerabilities**.
- Neither build commit touched a lockfile (`uv.lock` / `package-lock.json` unchanged — last lockfile change predates this change), so the audit posture is the previously-reviewed one.

## 3. Threat-model mitigations verified

| Mitigation | Verified in code? | Where |
|---|---|---|
| Ingress authn (HMAC canonical string + constant-time + absolute 5-min window; OAuth through the SSRF guard; fail-closed order) | **yes** | receiver.py:67-190; notifications.py:514; router.py:802-804 |
| Hub-as-producer source binding (Cedar permit on the dedicated client + `SOURCE_RE`, enforced `urn:` form) | **yes** | integration-hub-stack.ts (65d3aa70); publish.py:83,293; events.py:117 |
| Exactly-once dedupe (transactional triple + outbox + consumer `eventId` + unique rejection key) | **yes** | notifications.py:286-411; migrations 0018/0019/0120; flowback_consumer.py:172-203 |
| Lifecycle forward-only + mutation refusal (D7/D8; `source` immutable) | **yes** | flowback.py:84-101,198-285; appointments.py D8 guard; repository.py:1315-1320 |
| Mass assignment (closed patchable set + `extra="forbid"` + test pin) | **yes** | appointments.py:119-129,248-253; guard test |
| Scoping unchanged (delivered row-filter, zero new policy) | **yes** | D11; guard `test_unassigned_pm_gets_403_with_no_data` |
| Secrets handling (`assert_no_secrets` full envelope, hash-only audit, no full-payload logs, M2M secret never echoed) | **yes** | events.py:307-319; notifications.py:178-182; m2m.py:104-114 |
| SSRF (no new surface; OAuth leg pinned guard) | **yes** | receiver.py:158-174; ssrf.py (delivered) |
| DLQ replay safety (claim + release + unique rejection key + permanent acks) | **yes** | flowback_consumer.py:489-523,583-635; migration 0120 |
| Durable-wait isolation (route never reads/writes the correlation store) | **yes** | notifications.py (no correlation import/use); design D1 |
| 256 KB bound before evaluation | **yes** | notifications.py:83,516-522 |
| Parameterized SQL / no eval / sandboxed templating only | **yes** | hub + PM repositories; mappings.py (delivered) |
| cdk-nag clean / least-privilege IAM | **yes** | `cdk synth` exit 0; stack diffs (65d3aa70) |

## 4. Findings

**No blocker or major finding.** The threat-model carry-forwards:

| id | Severity | Status at this review | Owner |
|---|---|---|---|
| tm-1 | minor | **Open** — the D8 native-mutation refusal still has no ADDED spec requirement (test hook only). Deferred to archive per the factory's plan-stage decision (log entry 5); a traceability bookkeeping item, not a security defect. Thread m-1756 (product-analyst) stays open. | product-analyst |
| tm-2 | minor | **Resolved** — the build chose the documented-posture option (task 6.3): `services/integration-hub/README.md:292-300` pins the accepted rate-limit posture (no app-level bucket; API Gateway throttling backstop; floods observable via `hub_notification`). Verified in-thread m-2186; closed. | backend-developer |
| tm-3 | minor | **Resolved** — mass-assignment proof delivered and pinned (`test_source_fields_cannot_be_set_via_merge_patch`, parameterized over all three fields; §2.3). Verified in-thread m-2187; closed. | backend-developer |
| tm-4 | minor | **Resolved at build stage** — `hub_outbox` is in `GALAXY_OUTBOX_TABLES` and the quarantine alarm is dimensionless + table-agnostic (jest stack test committed). The deploy-stage confirmation (a deliberate quarantine row) stays in the 11.1 smoke list; the runbook redrive step is docs scope (tech-writer, m-2018). Verified in-thread m-2188; closed. | devops-engineer |

### Observations (non-findings, no fix required)

- **Contract prose nit:** the `receiveNotification` operation's processing-order description (integration-hub.yaml step 3) says an oversized body answers `400 InvalidInput`, while the 400 **response table** and the code both use `reason: PayloadTooLarge`. The response table is authoritative and matches the code (the contract suite pins `PayloadTooLarge`); the discrepancy is description prose only, with no behavioral or test impact. Recorded for the contract owner's awareness; not raised as a board finding.
- **At-least-once publish residual (documented, accepted):** under *concurrent* re-delivery the unique key admits one winner and the losers' best-effort republish can duplicate the envelope on the bus — the documented at-least-once guarantee with consumer `eventId` dedupe as the final layer (test-report "Risky spots" §1; design › Security › Replay). Not a defect; the concurrency leg is a deploy-smoke observation.

## 5. Board record

- m-2011 (test-engineer review-request, addressed to code-reviewer + security-reviewer): **answered in-thread** (m-2189) — the three risky spots (platform-keys-win nuance, written-not-run dev suite, m2m secret handling) covered against the threat model; the raiser closes.
- m-1757 (tm-2), m-1758 (tm-3), m-1759 (tm-4): verified in-thread (m-2186/m-2187/m-2188) and **closed** by the raiser.
- m-1756 (tm-1, product-analyst): **left open** — the fix (ADDED requirement) has not landed; deferred to archive per the factory decision. Not addressed to this reviewer; does not block the handoff.

```handoff
status: PASS
change: add-appointment-flowback
stage: review-security
agent: security-reviewer
summary: Security review of the add-appointment-flowback implementation (backend 32b0eb02 + infra 65d3aa70) against its threat model and AGENTS.md §8.6 — PASS, no blocker or major. Every required mitigation verified in the delivered code: shared verify_inbound (HMAC canonical string + constant-time + absolute 5-min window; OAuth through the SSRF guard; both routes identical), the accept transaction (transactional dedupe triple — no TOCTOU; assert_no_secrets over the full envelope; raw vendor body never enters it; 256 KB bound before evaluation), the D8 409 native-mutation guard (after Cedar, before any transaction; source immutable), the tm-3 mass-assignment proof (closed patchable set + extra=forbid + parameterized test pin), the consumer's resolution + match-first ingestion, and the hub event production (boundary-enforced urn:galaxy:integration-hub, no orderid, correlation carried). cdk synth exit 0 with cdk-nag active; npm audit 0 vulns; pip-audit clean; secret grep clean. The three resolved threat-model minors (tm-2/tm-3/tm-4) are verified and closed in-thread; tm-1 (product-analyst, ADDED requirement for the D8 refusal) remains open, deferred to archive — traceability bookkeeping, not a security defect.
artifacts:
  - openspec/changes/add-appointment-flowback/factory/review-security.md
issues: []
next: factory
```
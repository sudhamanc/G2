# Security review: add-service-ordering

Mode: `code` (post-test). Reviewer: `security-reviewer`. Branch
`change/add-service-ordering` (reviewed at a2ad5ad; implementation commits
a60d84b…835b2e7, test hardening eeb6b59). Baseline: AGENTS.md §7/§8.6 and
`factory/threat-model.md` (TM-SO-01/TM-SO-02, T-1…T-26, AR-1…AR-7).

## Verdict

**PASS** — no blocker, major or minor findings. Every threat-model mitigation
verified in the shipped code (table below). The two threat-model findings
(TM-SO-01, TM-SO-02) are **implemented and verified**; board threads m-0335 /
m-0336 answered and resolved in-thread (replies m-0354 / m-0355).

Gates re-run for this review:

| Gate | Result |
|---|---|
| `uv run pytest services/service-ordering/tests` | **383 passed** |
| `uv run pytest tests/security/test_service_ordering_security.py` | **57 passed** |
| `uv run --with schemathesis pytest tests/contract/test_service_ordering_contract.py` | **69 passed** |
| `uvx pip-audit` (workspace lockfile) | **No known vulnerabilities** |
| `npm audit` | 22 vulns, all in `tar` via the `skills` dev-tool chain — pre-existing, characterized and justified in `factory/test-report.md` §8.5 (no `--force`); not introduced by this change |
| `cdk synth` + cdk-nag | nag-clean per factory log (group 7, commit 835b2e7); suppressions carry written reasons (APIG4 handler-side auth, SQS4 internal DLQ, L1/IAM4/IAM5 documented) |
| Secret grep (`git grep -nE "(api[_-]?key\|secret\|password\|token)\s*[:=]"` over `services/service-ordering/`) | clean — only the legitimate `if not token:` check in m2m.py |

## Threat-model mitigations verified

| Ref | Mitigation | Verified in code | How |
|---|---|---|---|
| **TM-SO-01** | Decomposition state gate — a cancellation/final-state product order is a permanent no-op | **Yes** | `decomposition.py` `_decompose` step 3: `domain.is_decomposition_blocked(order_state)` after the order read; sync → 409 `StateConflict` naming the order state (`decomposition_blocked_message`); async → `outcome="no-op"` (log + ack, **no run row**). `DECOMPOSITION_BLOCKED_STATES = FINAL_STATES ∪ {assessingCancellation, pendingCancellation}` (`domain.py`). Tests: `test_decomposition.py::test_state_gate_sync_is_409`, `::test_state_gate_async_is_a_permanent_no_op`, `test_domain.py` state-gate trio, contract state-gate leg |
| **TM-SO-02** | `productOrderId` UUID-validated at every boundary + percent-encoded outbound segment | **Yes** | `domain.validate_product_order_id` (canonical UUID form, TMF 400 naming the field) called at **all four** boundaries: sync command body (`decompose_sync`), `GET /decomposition/{id}` path (`get_decomposition_run`), collection filter (`list_service_orders`), async `orderid` extension (`consumer._process` — non-UUID is permanent, log + ack). Both clients refuse non-UUID values before any outbound call and encode with `quote(canonical, safe='')` (`product_order_client._encode_segment`, `service_catalog_client._encode_segment`). Tests: `tests/security/test_service_ordering_security.py::test_f_*` (sync body, run path, collection filter, async orderid traversal shapes + valid-UUID-only) |
| T-1/T-4 | AuthN on every route | **Yes** | All 10 routes wired through `tmf_handler(..., auth=auth_config())` (required-by-default, ICA TM-02); `router.py` answers only unmatched routes directly (TMF 404, no protected data). `config.auth_config()` builds issuer/audience/JWKS from `GALAXY_AUTH_*` |
| T-2/T-11 | Fail-closed Cedar authz on every command | **Yes** | `orders.authorize_command` (single gate) called by `decompose_sync`, `update_service_order` (PATCH), `report_fulfillment_status`, `_state_action` (hold/unhold) and `create_cancellation` — **before any work**. `galaxy_common.policy.authorize` fail-closed (deny → 403 + audit; VP error → 503 + audit; no retry). Stack: `manageServiceOrder` Cedar policy pins the service-ordering M2M client id; `GALAXY_POLICY_FORCE_FAIL` never set. Security suite `test_d_*` (machine caller accepted, user denied 403, reads need a token but no Cedar, policy outage → 503) |
| T-5/T-6 | Mass assignment closed | **Yes** | Closed Pydantic models with `extra="forbid"`: `DecompositionCommand` (`{productOrderId}` only), `CancelServiceOrderCreate`, `FulfillmentStatusReport` + `PonrFact`, `ServiceOrderUpdate` (patchable allowlist `{description, category, priority, requestedStartDate, requestedCompletionDate, relatedParty}` — `state` never patchable). Null values rejected in merge-patch; state guard restricts PATCH to `acknowledged`/`inProgress`; no direct-create path (decomposition is the single creation path; orders always start `acknowledged` by construction). Contract `additionalProperties: false` on all four payloads (Schemathesis exercises it). Security suite `test_a_*` (mass-assignment keys 400 naming the key, rejected payloads change nothing) |
| T-7 | Injection — bound parameters only; `fields=` never in SQL | **Yes** | `repository.py`: every statement a fixed literal with `%s` placeholders; collection filters use fixed condition literals keyed by `_LIST_CONDITION_ORDER`; the PATCH `SET` clause is built from the fixed `_PATCHABLE_COLUMNS` dict (identifiers are module constants, values parameters). `fields=` is a post-query projection (`orders.parse_fields`/`apply_fields`, allow-listed, unknown attribute → 400). `{id}` path values UUID-parsed server-side (404 on malformed). Security suite `test_b_*` (filter/path/paging injection rejected, hostile values bound) + `test_e_*` (projection does not change SQL text) |
| T-8 | SSRF | **Yes** | No caller-supplied URL is ever fetched: the only outbound calls are the fixed `GALAXY_PRODUCT_ORDERING_API_URL`, `GALAXY_SERVICE_CATALOG_API_URL` and `GALAXY_HUB_PUBLISH_URL` from stack config (validated absolute http(s) at client construction), plus fixed JWKS/VP/Secrets/token endpoints. The residual path-segment item is closed by TM-SO-02 (UUID validation + percent-encoding) |
| T-9/T-10 | Secrets hygiene | **Yes** | `m2m.py`: secret read from Secrets Manager at run time (`galaxy/dev/service-ordering/m2m-client-secret`), **never logged, cached or returned** — only the exchanged token is cached (55 min); the token-exchange error path names only the exception type (the request body carries the secret, never echoed). `OutboxWriter` runs `assert_no_secrets` before every outbox row (py-common, fail-closed) and the hub boundary re-checks (delivered). Stack outputs are endpoint + queue URL/ARN only; `GetSecretValue` scoped to the secret path on both functions (trailing wildcard confined to the secret path, IAM5 suppression documented). Security suite `test_c_*` (sentinel secret absent from token-exchange failure, failure responses and outbox rows) |
| T-12/T-15 | Idempotency / duplicate decomposition | **Yes** | `IdempotencySpec(required=True)` on decomposition, status report and cancel-create (principal-scoped gateway; failed commands do not consume the key); `decomposition_run UNIQUE(product_order_id)` is the cross-entry, cross-principal guard — `UniqueViolation` → rollback → original result (no second set, no second event); transient failures store nothing. Consumer dedupes on `data.eventId` (claim `service-ordering#<eventId>`, 7-day TTL, released on transient failure). Hold/unhold carry no key but are naturally idempotent via the state guard (a retry finds `held`, not `inProgress` → 409) |
| T-16 | State-machine bypass | **Yes** | One `ALLOWED_TRANSITIONS` map over the 11-state set; final states have no outgoing edges; every mutation goes through `validate_transition`/`map_signal`; disallowed → 409, state unchanged, **no event**; the order is re-loaded inside the transaction (in-transaction re-validation on OCC retry); no signal lists `held`; no aging/TTL anywhere (structural 12-month rule, D8) |
| T-17/AR-1 | Async channel trust note | **Yes (accepted)** | Queue policy verified in `infra/lib/service-ordering-stack.ts`: `SendMessage` only from `events.amazonaws.com` with `aws:SourceAccount` + `aws:SecureTransport=true`, plus an explicit non-TLS `Deny` (AwsSolutions-SQS4). Consumer runs no JWT/Cedar step by design (AR-1 accepted with the recorded forward obligation) |
| T-18 | Dependency outage → silent acceptance | **Yes** | Evaluation runs before any write (all-or-nothing, D6); both clients map connection error/timeout/5xx/3xx/401-403 → 503 `DependencyUnavailable` (nothing stored, key not consumed); dependency 404 → 404/400; no in-path retries; negative results never cached; 60 s TTL cache only for immutable active specs; evaluation request bounded (≤ 100 characteristics, ≤ 100 sites, ≤ 64 KB enforced before calling) |
| T-19 | PONR-fact abuse | **Yes** | `manageServiceOrder` gates every report (the PONR reporter is a trusted machine identity); `PonrFact.pastPONR` is `true`-only (monotonic — `update_item_ponr` writes `True` unconditionally, an un-report cannot clear a fact); `itemId` must belong to the service order (`validate_ponr_item_ids` → 400); a fact never moves a state to `cancelled` by itself; `ponr_details.reportedBy/reportedAt` recorded |
| T-21 | DoS bounds | **Yes** | Stage throttle 100 rps / 50 burst; `limit` ≤ 1000 / `offset` ≥ 0 (schema-violating values rejected, no silent clamping); `items[]` ≤ 100; evaluation bounds above; queue batch 10 + DLQ `maxReceiveCount` 5 |
| T-22 | Correlation id bounds | **Yes** | `resolve_correlation_id` substitutes a fresh id on mismatch (never echoed, never logged raw); the router's 404 path uses the same resolver; the async entry seeds from the event's `correlationid` extension (hub-validated envelope — see Observation 1) |
| T-26 | Revision-diff poisoning | **Yes** | Revisions only through product-ordering's gated API; the diff is computed through the catalog's deterministic seam (no caller-supplied decomposition results accepted); match key = source item + spec + site (`DesiredItem.match_key`); post-PONR items never modified (reported); every update stamped with the revision id + `service_order_revision` traceability row |

## Checks performed (code-mode checklist)

- **Access:** authn on every route (all 10 via `tmf_handler(auth=...)`); authorization on every command; least-privilege IAM per function verified in the stack (API: DSQL connect, `IsAuthorized` on the policy-store ARN, scoped `GetSecretValue`, five idempotency verbs, **no SQS**; consumer: scoped `GetSecretValue`, dedupe Get/Put/Delete, `grantConsumeMessages` on the delivery queue + DLQ only, **no VP, no JWT vars**; migration: DSQL connect only; hub-registration: secret read only). `cdk-nag` clean with documented suppressions.
- **Input handling:** Pydantic v2 closed models at every boundary; parameterized SQL only (no f-string/concatenation in any statement — the two `.format`/`+` sites build from module-constant dicts); no `eval`/`exec`; no unsafe deserialization (`json.loads` only, type-checked); no JSONata/templating in this change.
- **Secrets:** Secrets Manager references only; nothing in code, env (only the client **id**, never the secret), logs, events or step results (no durable steps); model API keys N/A (no model calls in this change).
- **Dependencies:** `pip-audit` clean (re-run for this review); `npm audit` findings pre-existing dev-tool chain, characterized in the test report.
- **Frontend:** N/A (no UI in this change).
- **Agents:** N/A (no agents/MCP tools in this change; T-13 forward obligation recorded in the threat model).

## Observations (recorded, no action)

1. **Consumer correlation seeding:** `consumer._process` uses the event's
   `correlationid` extension as-is (`str(detail.get("correlationid") or
   new_correlation_id())`) without re-running `resolve_correlation_id`. The
   envelope is hub-validated at publish time and the queue is IAM-only
   (AR-1), so the value is trusted-input by construction; Powertools logs
   structured JSON (control characters escaped). Recorded as covered by
   T-22/AR-1 — not a finding.
2. **`create_cancellation` authorizes before UUID-parsing**
   `body.serviceOrder.id`: the Cedar decision runs on the raw id, then a
   malformed id is a 404. Authorization is never skipped; no hole.
3. **Dedupe-claim crash window** (threat-model observation, re-confirmed): a
   crash between the claim `PutItem` and the commit leaves the claim in place;
   the redelivery is skipped and the sync entry recovers by construction.
4. **`http` (non-TLS) scheme is accepted** by both clients if configured — the
   stack always supplies the https API Gateway URLs; configuration-level, not
   request-level.

## Board

- m-0335 (TM-SO-01) and m-0336 (TM-SO-02): answered in-thread with the
  verifying commits/tests (replies m-0354 / m-0355) and **resolved**.
- No open threads addressed to `security-reviewer` at review time
  (`threads --open --to security-reviewer` → none).
- No findings to post (verdict PASS, zero findings).
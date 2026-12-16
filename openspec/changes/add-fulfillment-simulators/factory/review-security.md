# Security review: add-fulfillment-simulators (Cosmos + OSO fulfillment simulators)

Mode: `code` (post-test). Inputs: `factory/threat-model.md` (T-1..T-18,
residuals M-1..M-5), `factory/test-report.md` (PASS, 34/34 scenarios),
`design.md`, `contracts/openapi/simulators/{cosmos,oso}.yaml`, the committed
implementation (`packages/fulfillment-core` + `simulators/cosmos` +
`simulators/oso`, build 393b94ba + the TEST-FS-1..5 fix commit 6ba3aaec),
`tests/security/test_fulfillment_simulator_security.py`,
`tests/contract/fulfillment_simulator_wsgi.py`, AGENTS.md §7/§8.6.

## Verdict: **PASS** (one minor finding, SEC-FS-1; no blocker/major)

Every required threat-model mitigation is present in the delivered code and
proven by named tests. The single minor finding is a fail-closed edge case
consistent with the delivered CPQ/NRM precedent — a follow-up, not a release
blocker. The group-7 CDK stacks are not yet built (pending infra leg — see
§4).

---

## 1. Threat-model mitigations verified in the delivered code

| # | Threat | Verified | Evidence (code + tests) |
|---|---|---|---|
| T-1 | Unauthorized control-plane operation | **Yes** | `router.py::_require_admin` — fail-closed `"admin" in caller.roles` on the **verified** JWT (CPQ `_require_admin` precedent); every control core wrapped in `_admin_guarded` **and** built with `tmf_handler(auth=auth_config())` (factory auth required-by-default). Rejections are TMF-shaped 401/403 with no state change (`test_a4`, `test_control_rejections_change_no_state`). |
| T-2 | Route confusion between the two auth regimes | **Yes** | Disjoint prefixes (`/v1/*` vs `/_sim/<sys>/*`); `_match` checks each surface's own route table — a request never falls through; `_matches` is exact-match or a **single-segment** substitution (no `/` in the segment, no `..` crossing). 9 normalization/encoding probes (`test_a7`, `test_normalization_probes_do_not_cross_surfaces`): every probe 401/404, never the other regime's authorized path. The auth matrix covers **all 13 operations** (9 control × no-token/non-admin/admin + 4 vendor × missing/wrong key): `test_router_auth.py` (the full 13-op matrix) + the security suite `test_a1..a8` end-to-end through each shell's real router. |
| T-3 | Callback spoofing | **Yes** | `signing.py::sign_callback` — HMAC-SHA256 over `"<epochSeconds>.<raw body>"`, epoch-seconds decimal string (the hub receiver's `int()`-parse contract, m-1074). The secret is read **at delivery time** from Secrets Manager (`callback.py::_registry_callback_secret`, env ARN only), never logged/cached/returned; split-secret IAM (dispatcher reads only the callback-hmac secret). The hub's delivered receiver does the constant-time compare (out of this change's scope; verified previously). |
| T-4 | Callback replay | **Yes** | The simulator side: conditional delivery mark (`store.mark_callback_state`, condition `callbackState = :scheduled`) makes lane-overlap double-POSTs no-ops; the hub receiver's ±300 s window + correlation state machine (delivered) neutralizes in-window replay. The signed canonical string pins epoch seconds, never ISO. |
| T-5 / **M-1** | Early/non-terminal callback delivery | **Yes — M-1 landed and proven** | `callback.py::_deliver` step 2: the delivery path **re-checks `now >= callbackDueAtMs`** and **materializes a terminal status** before POSTing — an early-surfacing fast-lane message (queue injection, visibility-timeout anomaly, SQS delay violation) returns `not-due`/`early-message` with **no POST**, work stays `scheduled`; a non-terminal materialized status fails closed (`noop`/`non-terminal`). Proven by sec `test_e1_m1_early_message_performs_no_post` (due−1 ms → no POST), `test_e2_m1_early_sqs_message_via_dispatcher_performs_no_post` (the full SQS→dispatcher path, `opener.requests == []`), `test_e3` (at due → delivered with a **terminal** status), CF `m1_early_message_no_post` (both shells) + core `test_m1_early_message_performs_no_post`. The M-1 carry-forward is **closed**. |
| T-6 | SSRF via `callbackUrl` | **Yes** | `url_guard.py::validate_callback_url` — https-only; IP literals **and every resolved address** checked against `is_private`/`is_loopback`/`is_link_local`/`is_unspecified`/`is_multicast` (covers 127/8, 10/8, 172.16/12, 192.168/16, 169.254/16 incl. IMDS `169.254.169.254`, fc00::/7, ::1, fe80::/10; Python's `is_private` also catches IPv4-mapped `::ffff:x`); **fail closed** on resolution failure and on malformed resolver answers; runs at config-write (`config.py::validate_config_update` → `url_validator`, previous config kept on 400) **and at every send** (`callback.py` step 4 — guard failure aborts the send, logs, leaves the work `scheduled`); redirects not followed (`_NoRedirect` — a 3xx surfaces as an error). Tests: sec `test_c1` (all 8 blocked-range literals → 400, previous kept), `test_c2` (public host accepted), `test_c3` (host resolving to 10.0.0.7 → 400), `test_c4` (resolution failure → fail closed), `test_c5` (send-time abort → no POST to the metadata address, work stays `scheduled`). The contract harness runs the **real** guard with a fake public resolver (`fulfillment_simulator_wsgi.py::_public_resolver`) — the https/host/IP-literal rules are enforced in the generated suite; the real resolution behaviour is exercised by the security suite. Residuals M-4 (DNS TOCTOU bounded by the admin-only surface; CGNAT 100.64/10 not blocked) are recorded in the threat model and consistent with the delivered CPQ/NRM precedent; **one shared copy** in `fulfillment-core` means any future guard fix lands in both simulators at once. |
| T-7 | SSRF via registry `baseUrl` | **Yes (delivered, out of scope)** | The hub's delivered SSRF guard covers registry-resolved targets (re-check per resolution; registered-hosts-only in `live` mode). The simulators introduce no new hub-side outbound path. |
| T-8 | Secret leakage | **Yes** | Secrets Manager ARNs in env vars only (`SIM_API_KEY_SECRET_ARN`, `SIM_CALLBACK_HMAC_SECRET_ARN`); values read at run time, never logged/cached/returned; the api-key cache holds the value per warm environment for 300 s (rotation picked up within the TTL; the value is never logged). No SM ARNs in payloads/records (m-0349). Tests: sec `test_b1`/`test_b1b` (callback payload + headers + signature expose neither sentinel value nor any ARN; `assert_no_secrets` passes), `test_b2` (control responses + records clean), `test_b3` (log lines clean over the M-1-absorb and guard-abort paths, capture asserted non-empty), `test_b4`/`test_b5` (secrets grep over the three packages — value-like literal assigned to a secret identifier: none). **Independent re-run of the task grep** (`git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` over the three packages): clean — every match is a keyword argument, type annotation, env-var name or docstring. |
| T-9 | Work-state tampering / executable scenario content | **Yes** | Conditional writes are the concurrency control: accept = `TransactWriteItems` with conditional `IDEM#` put (one winner; loser replays the stored original); delivery mark guarded by `callbackState = :scheduled`; cancellation guarded by `attribute_not_exists(cancelledAt)` with the settled-work 409 **before any write** (`cancel_work_order` materializes first). Scenario scripts and work-type definitions are **data, never executable input** — no `eval`/`exec`/JSONata/`pickle`/`yaml.load`/`subprocess` anywhere in the three packages (independent grep: clean); the only randomness is the sha256 `frac` derivation (no `random` module). |
| T-10 | DoS on the vendor/control edge | **Yes (residual M-3 recorded)** | `latencyMs`/`timeoutHoldMs` bounded ≤ 25 000 (config validation + contract schema `maximum: 25000`); `failureRate` 0–100; `offset` ≤ 1 000 000 / `limit` ≤ 1 000 (`_int_param`/`_query_int`); TTL 30 d + reset bound the tables; the auth/validation gates write nothing (401 → no record; 400 → no work item). Residual M-3 (no per-API-key rate limit beyond the stage throttle; no reserved-concurrency cap) is recorded in the threat model — accepted for the dev/demo account. |
| T-11 | Privilege escalation across functions/systems | **Pending infra (see §4)** | The code-side split is correct (router: api-key secret only; dispatcher: callback-hmac only + own-queue ESM; seed: `GetItem`+`PutItem`, no secret access; Scheduler invoke → dispatcher only; one parameterized stack class instantiated twice). The CDK stacks (group 7) are not yet built, so the IAM grants and `cdk-nag` cannot be verified yet — sec `test_g_no_events_iam_grant_in_the_stacks` skips until they land. |
| T-12 | Repudiation | **Yes (residual M-2 recorded)** | Work records carry refs, scenario-at-call, status, timestamps, correlation ids; delivery results recorded per attempt. M-2 (control-plane ops do not record the calling admin's identity on the simulator's own records; CloudWatch retains it) — recorded, consistent with the CPQ/NRM precedents. |
| T-13 | Idempotency-key abuse | **Yes** | Cross-operation key reuse (accept vs cancel) → vendor 400 (`accept.py`, `cancel_work_order`); **failed** commands do not consume the key (no `IDEM#` write on any rejection path — `test_f2`); the `failureRate` overlay keys on the **call counter**, not the key (a rejected call never poisons it — `scenario.py::failure_rate_hit`); concurrent same-key accepts resolve through the conditional transaction — one winner, loser replays the stored original (`test_f1`, `test_f3`). |
| T-14 | Vendor API abuse | **Yes** | `X-Api-Key` verified **first** (`_vendor_guarded` — 401 writes no record, no state; `test_a5`/`test_a6` assert the listing is still empty after a rejected call); closed Pydantic boundary models (`extra="forbid"` — `models.py`, mirroring the contracts' `additionalProperties: false`); closed `WORKTYPE#` catalog; `relatedWorkRef` must resolve with the same `orderItemRef`; deterministic `workId` (48-bit sha256 truncation) with conditional writes guarding collisions. The api-key comparison is **constant-time** (`hmac.compare_digest`, never `==` — `test_d1` code-inspection guarantee + the router source). |
| T-15 | Simulator becomes a production path / poisons real flows | **Yes** | The simulators publish **no hub events**: no `put_events`/`PutEvents`/EventBridge/outbox code in the engine or either shell (sec `test_g_no_hub_event_publishing_code` + independent grep: clean); completions ride the response, the signed callback and the pollable status only. The IAM-grant leg (`test_g_no_events_iam_grant_in_the_stacks`) skips until the group-7 stacks land. Registry `mode: simulator` + dev-only deployment + `cdk destroy` teardown (threat model §5). |
| T-16 | Prompt injection / agent tool overreach | **N/A** | No agents, no MCP tools, no UI in this change (proposal Out of scope). Seam recorded in the threat model: the two contracts are the future tool surface. |
| T-17 | Information disclosure through reads | **Yes** | All control reads admin-gated (T-1); `fields=` allow-lists reject unknown attributes (TMF 400) and **never drop the resource's required fields** (the TEST-CPQ-1/TEST-FS-2 convention — `history.py::project_fields` with the per-resource `*_REQUIRED_FIELDS`; an all-whitespace selection is treated as absent — TEST-FS-4); the exposed fields (ids, refs, scenario, delivery results, counters) are non-sensitive; `callbackUrl` (the hub receiver's public URL) is admin-visible only. |
| T-18 | Determinism predictability | **Yes (by design)** | Accepted residual — the spec requires deterministic replay under a fixed seed; synthetic data only. |

## 2. Focus-area checks from the handoff

1. **Control API auth** — verified: the api-key constant-time compare
   (`hmac.compare_digest`) gates **all 4 vendor operations** (gate order
   step 1 — a 401 writes no record, no state); the control surface is gated
   per-operation (Cognito JWT via `tmf_handler(auth=...)` + `_require_admin`)
   over **all 9 control operations**; the full 13-operation auth matrix is
   covered (core `test_router_auth.py` + sec `test_a1..a8`), including the
   no-state-change legs and the 9 normalization/encoding probes.
2. **Secrets-never-exposed** — verified: sentinel values + `assert_no_secrets`
   over callback payloads, control responses, records and log lines (sec
   `test_b1..b3`); no SM ARNs in payloads/records; the independent task grep
   over the three packages is clean (sec `test_b4`/`test_b5` + my re-run).
3. **url_guard at write AND send** — verified: the guard runs at config-write
   (`validate_config_update`) and at every send (`callback.py` step 4,
   fail closed, work stays `scheduled`); the delivered guard rejects private,
   loopback, link-local, metadata (169.254.169.254), IPv6 ULA/loopback/
   link-local, unspecified and multicast addresses on literals **and every
   resolved address**, fails closed on resolution failure, and redirects are
   not followed. The contract harness runs the real guard with a fake
   resolver; the security suite proves the blocked ranges end-to-end
   (`test_c1..c5`).
4. **M-1 early-callback hardening** — verified: `callback.py::_deliver` step 2
   re-checks `now >= callbackDueAtMs` and materializes a terminal status
   before POSTing; an early message performs **no POST** and leaves the work
   `scheduled` (sec `test_e1`/`test_e2`, CF `m1_early_message_no_post`, core
   `test_m1_early_message_performs_no_post`). The security-relevant invariant
   holds even under SQS delay violation or message injection.
5. **Idempotency/concurrency** — verified: no duplicate work-order acceptance
   (conditional `IDEM#` put inside `TransactWriteItems` — one winner per key,
   loser replays the original; `test_f1`); failed accepts do not consume the
   key (`test_f2`); cross-operation key reuse → 400 (`test_f3`); the
   delivery mark and cancellation are conditional (guards 2–4).
6. **failureRate/latency configuration** — verified: `latencyMs`/
   `timeoutHoldMs` bounded 0–25 000, `failureRate` 0–100, `callbackDelayMs`
   ≥ 0 (unbounded upper by ADR-0021), closed body (unknown keys — including
   the read-only counters — → 400, previous config kept); `callbackUrl` is
   url-guarded at write and send, so a malicious callbackUrl cannot be stored
   or sent. **TEST-FS-5 (sub-1e-128 underflow) verified fixed**:
   `config.py::_ddb_safe_rate` normalizes a nonzero rate whose decimal
   exponent is below −128 (DynamoDB's serializer `Emin`) to `0.0` — the value
   the overlay behaves as anyway — so a schema-valid body can no longer 500.
7. **No-hub-events** — verified: no event-publishing code in the engine or
   either shell (sec `test_g` + independent grep); the IAM-grant leg skips
   until the group-7 stacks land.
8. **AGENTS.md §8.6** — all routes authenticated (vendor: `X-Api-Key`
   constant-time; control: Cognito JWT + `admin`, required-by-default at the
   factory — the vendor routes' `exempt=True` is the documented APIG4
   handler-side-auth ack, the key check **is** the authentication); input
   validation at every boundary (closed Pydantic models, closed config body,
   bounded query params, TM-02 correlation-id validation with substitution —
   never echoed); no mass-assignment vector (no PATCH surface; `PUT /config`
   is a closed merge body). **cdk-nag: pending** — the group-7 stacks are not
   yet built (see §4).

## 3. Findings

| Id | Severity | File:line | Finding | Fix guidance | Owner |
|---|---|---|---|---|---|
| SEC-FS-1 | **minor** | `packages/fulfillment-core/src/fulfillment_core/router.py:110` | `_api_key_ok` compares the supplied `X-Api-Key` (str) against the secret (str) with `hmac.compare_digest`. `compare_digest` on **str** raises `TypeError` when either side contains non-ASCII characters (HTTP header values are latin-1; a non-ASCII key is reachable). The exception is contained by `tmf_handler` as a generic TMF 500 — **fail closed** (no state change, no data, no internal detail), but a malformed key should answer the vendor 401, not a 500. Note: the delivered CPQ/NRM simulators use the same str-compare pattern, so this is a platform-wide edge, not a regression introduced here. | Compare **bytes** instead: `hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8", "replace"))` (bytes compare_digest accepts any byte sequence and stays constant-time), or catch `TypeError` → vendor 401. Apply to the CPQ/NRM routers in the same follow-up if the platform wants one convention. | backend-developer |

No blocker or major findings. Per the verdict rules, minors alone → **PASS**.

## 4. Pending infra leg (not a finding — recorded)

The group-7 CDK stacks (`infra/lib/fulfillment-simulator-stack.ts` and its
instantiations) are **not yet built**, so the following cannot be verified in
this review and are deferred to the deploy stage:

- the per-function IAM grants (router: api-key secret only + own-queue
  `sqs:SendMessage`; dispatcher: callback-hmac only + own-queue ESM receive,
  no Put/Scan/Delete; seed: `GetItem`+`PutItem` only; Scheduler invoke →
  dispatcher only) and the absence of any `events:PutEvents` grant;
- `cdk-nag` cleanliness (the threat model records the documented acks: APIG4
  handler-side auth, DDB3, SMG4 ×2, IAM4, IAM5, SQS4);
- the secret creation (`generateSecretString`, random 64-char values) and
  the teardown runbook;
- sec `test_g_no_events_iam_grant_in_the_stacks` (skips until the stacks
  land) and the deploy-gated real-AWS suite (task 8.4, 24 checks).

The code-side split is correct (verified above); the stacks must match the
threat model §9 IAM table when they land.

## 5. Dependency audits

- **pip-audit** (uv workspace, re-run at this review): **no known
  vulnerabilities** (exit 0).
- **npm audit** (`--omit=dev`): 0 production vulnerabilities (test report;
  this change is Python-only and touched no npm files — the 22 dev-toolchain
  findings are pre-existing and out of scope).

## 6. TEST-FS-1..5 fix verification (commit 6ba3aaec)

- **TEST-FS-1** — `accept.py::work_resource` defaults `parameters` to `{}`
  (`work.get("parameters") or {}`): a schema-valid request always yields a
  schema-valid response. Verified.
- **TEST-FS-2/TEST-FS-4** — `history.py::project_fields` keeps every
  per-resource required field (the `*_REQUIRED_FIELDS` tuples) and treats an
  all-whitespace selection as absent. Verified.
- **TEST-FS-3** — `router.py::_accept` reads the handler-resolved correlation
  id (`get_correlation()`) instead of re-resolving: the recorded id and the
  echoed header are the same id on the invalid-inbound path. Verified
  (`test_accept_records_the_same_correlation_id_it_echoes`).
- **TEST-FS-5** — `config.py::_ddb_safe_rate` normalizes sub-1e-128
  `failureRate` values to `0.0` (DynamoDB serializer `Emin=-128`): no
  schema-valid body can 500 the config write. Verified.

None of the five fixes introduces a new attack surface (all are validation/
serialization hardening; the closed config body, the url guard and the auth
gates are untouched).

## 7. Board threads

- **m-1866** (test-engineer → security-reviewer, this change): replied with
  the M-1 + security-suite verification; the M-1 carry-forward is closed.
- **m-1883** (test-engineer → reviewers, add-installed-base-read-and-adopt):
  acked — that change's security review runs in its own review-security
  dispatch, outside this handoff's scope.
- **SEC-FS-1** posted as a minor challenge to @backend-developer (follow-up,
  not a release blocker).
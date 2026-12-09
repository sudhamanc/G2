# Code review: add-project-reporting-and-appointments

> **Re-review (2026-12-09, after fixes 2f79b7a / d6c2ef0 / 522768c / 0265be5): verdict PASS.**
> All four findings RC-1..RC-4 verified fixed in-thread (board m-0943..m-0946 verified+closed,
> verification replies m-0963..m-0966; review-request m-0962 answered m-0967). Evidence:
> RC-1 — fixed `GALAXY_IDEMPOTENCY_KEY_PREFIX` passed to both `persistence.configure` and
> `@idempotent` (idempotency.py:261-266); confirmed against the installed Powertools that
> `configure` uses `key_prefix or {AWS_LAMBDA_FUNCTION_NAME}.{qualname}` (persistence/base.py:109-110),
> so the record key is entry-independent; both pinning tests proven **sensitive** by re-running
> them under an in-process probe patching the prefix to `None` (pre-fix behaviour) — both FAIL
> without the fix, and the cross-entry test passes in isolation (not order-dependent).
> Shared-table collision check: all 139 static handler names across services/packages are unique;
> the dynamic names (party-account consumer, pm commands) intentionally reuse the same component's
> REST handler names (TM-PA-03/D6) — the fix makes that documented cross-entry sharing hold in
> production; no component relied on per-function-name isolation. RC-2 — `resolve_correlation_value`
> (same `CORRELATION_ID_RE` validate+substitute, redacted logging) used at both async entry points
> (commands.py:222, command_consumer.py:101); tests assert the raw value appears nowhere in the
> outbox envelope. RC-3 — `jeopardy_rollup_by_site`, `_SELECT_JEOPARDY_MILESTONES`, `_seed_milestone`
> fully removed (grep-verified); contracted behaviour stays covered on the production path.
> RC-4 — public `IdempotencyGateway.peek_duplicate` seam (idempotency.py:320-350); commands.py has
> no remaining private-internals references and uses the result only as `is not None` (no stored-response
> shape leak). 170553b is a benign lint-config pin (`known-first-party = ["galaxy_common"]`); root-level
> ruff check passes. Suites re-run under review: py-common 172 passed, project-management 425 passed;
> ruff, ruff format and mypy --strict clean on both. The original review follows.

**Verdict: CHANGES_REQUESTED** (1 major, 3 minor) — *superseded by the PASS re-review above*
**Reviewer:** code-reviewer · **Date:** 2026-12-09 · **Branch:** `change/add-project-reporting-and-appointments` @ `a28211a`
**Scope:** build groups 2-8 — `services/project-management/src/project_management/**` (router, reads, appointments, reports, events, commands, command_consumer, repository, pdf, domain, deps, config, models), the `contracts/openapi/project-management.yaml` + `contracts/asyncapi/project-management.yaml` deltas, the migrations 0021-0028, the infra command-queue wiring (task 7.1, R1 side) and the test stage (group 8).

---

## Summary

The delivery is strong. The TMF646 state machine is implemented exactly as designed (D2/D3, ADR-0018): terminal states reject any patch, reschedule fields are gated to `initialized`, every accepted transition appends a server-side `{from,to,at,by}` entry from the verified JWT `sub`, and the outbox row is written in the same transaction — so a rejected change publishes nothing. Scoping reuses the delivered Cedar actions with per-item decisions before any aggregation and ICA-09 row-filtering on collections, failing closed. The contracts are clean (closed payloads, `readOnly` scoping keys, required `Idempotency-Key` parameter, paging headers, `fields=` allow-lists, TMF `Error` on every failure), the SQL is parameterized throughout with typed filter/sort columns and `CREATE INDEX ASYNC`, the PDF renderer uses plain-text APIs only with control-character stripping and contained errors, and the R1 producer-trust gap is closed on both sides (CDK: no `sqs:SendMessage` grant; consumer: fail-closed envelope + trust-invariant test). All three suites re-ran green under review (424 unit + 113 contract + 50 security).

One **major** finding blocks: the async command entry does **not** share idempotency records with the REST entry in production, contrary to the explicit claim in `commands.py` and design D6/R12 — Powertools prefixes the record key with `AWS_LAMBDA_FUNCTION_NAME`, and the router and command-consumer are different Lambda functions. Three minors: the async path skips the TM-02 correlation-id validation the REST path enforces; `repository.jeopardy_rollup_by_site` is dead code duplicating the D4 aggregation; and `commands.py` reaches into py-common private internals to align its duplicate pre-check.

---

## Findings

### RC-1 — major — sync and async command entries do NOT share idempotency records in production

**File:** `services/project-management/src/project_management/commands.py:87-107, 246-288` (with `packages/py-common/src/galaxy_common/idempotency.py:109-110, 185`)
**Owner:** backend-developer (code); technical-designer (design D6 wording if the per-entry semantics are kept)

**Problem.** `commands.py` states: *"The handler names are the same as the REST router's `tmf_handler` names, so a sync and an async submission of the same command share one principal-scoped idempotency record (D6/R12)."* This is false in production. Powertools' `BasePersistenceLayer.configure` builds the record-key prefix as `f"{AWS_LAMBDA_FUNCTION_NAME}.{function_name}"` (`.venv/.../idempotency/persistence/base.py:109-110`), and `_get_hashed_idempotency_key` returns `f"{self.function_name}#{hash}"` (line 185). The REST entry runs in the **router** Lambda; the async entry runs in the **command-consumer** Lambda (`infra/lib/project-management-stack.ts` — two distinct `GalaxyPythonFunction`s). Verified empirically:

```
REST  : galaxy-dev-projectmanagement-router.galaxy_common.idempotency...#bc7e424d...
ASYNC : galaxy-dev-projectmanagement-commandconsumer.galaxy_common.idempotency...#bc7e424d...
SHARED RECORD ACROSS ENTRIES: False
```

The effective key (`appointment.create#<sub>#<hash(key)>`) is identical on both paths, but the record key is not — so a duplicate submitted through the **other** entry with the same `Idempotency-Key` and principal executes again and creates a second appointment/report. The unit tests cannot catch this: `AWS_LAMBDA_FUNCTION_NAME` is unset in tests, so both entries resolve to `test-func` and the keys coincide — a test-environment artifact masking a production divergence.

**Why it matters.** Design D6 promises *"async messages carry the key in the message envelope, so a redelivered or duplicated command returns the original result and creates nothing twice"*, and threat-model R12 (major) mitigates double-effect via the *"shared principal-scoped IdempotencyGateway"*. Queue redelivery (the main duplicate vector) **is** covered — same consumer Lambda, same record. But the cross-entry guarantee the code and design explicitly advertise does not hold, and the future trusted producers (order-operations backends, per the CDK comment) will rely on it. A client that times out on REST and retries via the queue (or vice versa) with the same key gets a double booking.

**Suggested fix (pick one, decide with technical-designer):**
1. Make the record key entry-independent: pass a fixed `key_prefix` (e.g. the handler name or a component constant) through `IdempotencyGateway` -> `persistence.configure(key_prefix=...)`, so the Lambda function name leaves the key. This is a py-common change affecting every component's existing records (orphans them — acceptable for a showcase, but needs a note and a re-key test); or
2. Keep per-entry idempotency and correct the claim: fix the `commands.py` docstring and design D6/R12 to state that duplicate protection is per-entry (queue redelivery covered; cross-entry duplicates are not deduplicated), and record the decision.

Either way, add a test that pins the cross-entry behaviour (e.g. set `AWS_LAMBDA_FUNCTION_NAME` differently for the two paths and assert the intended outcome).

---

### RC-2 — minor — async path skips the TM-02 correlation-id validation the REST path enforces

**File:** `services/project-management/src/project_management/commands.py:239`; `command_consumer.py:97`
**Owner:** backend-developer

**Problem.** `execute_command` uses `envelope.correlationId` verbatim (`correlation_id = envelope.correlationId or new_correlation_id()`), and `CommandEnvelope.correlationId` carries only `min_length=1` — no charset bound. The REST path validates the inbound header against `CORRELATION_ID_RE` (`^[A-Za-z0-9._-]{1,64}$`) and **substitutes** a fresh id on mismatch (`galaxy_common/observability.py:103-127`, TM-02). The unvalidated value flows into `use_correlation` (every log record of the invocation) and into the outbox envelope's `correlationid` extension + `data.correlationId` via `events._correlation_id()` — so a control-character-bearing id can ride into logs and event envelopes. Design §7 lists *"X-Correlation-Id substitution (never echoed, never logged raw)"* as a build obligation; the async entry is the one path that skips it.

**Why it matters.** The envelope comes from a trusted producer, but the `correlationId` is a pass-through of the **end caller's** header — the trust boundary does not extend to its content. Worst case: log injection, or an invalid envelope extension the hub rejects -> publish failure -> sweeper retry loop on a poison row.

**Suggested fix.** Validate `envelope.correlationId` against `CORRELATION_ID_RE` in `execute_command` (or `parse_envelope`) and substitute a fresh id on mismatch — same as the REST path. One-line fix + a test with a malformed envelope correlation id.

---

### RC-3 — minor — dead code: `repository.jeopardy_rollup_by_site` duplicates the D4 aggregation and has no production caller

**File:** `services/project-management/src/project_management/repository.py:1594-1616` (exported at line 62)
**Owner:** backend-developer

**Problem.** `jeopardy_rollup_by_site` is exported in `__all__` and unit-tested (`test_repository.py:1127-1175`), but no production code calls it: `reads.get_jeopardy_summary` uses `repository.jeopardy_rollup_inputs` + the pure `reports.aggregate_jeopardy`. Two implementations of the same roll-up (site grouping, multi-site fan-out, the no-covered-site fallback) now exist — a drift risk, and the repository variant's fallback semantics (milestone with no covered site -> `site_id: None` entry) differ from the pure function's (drop unless exactly one site).

**Why it matters.** AGENTS.md §8.5: no dead code. A future agent wiring the "wrong" roll-up gets different grouping behaviour than the contracted one.

**Suggested fix.** Delete `jeopardy_rollup_by_site` (and its tests), or wire it in if it was the intended implementation — but only one of the two should survive.

---

### RC-4 — minor — `commands.py` depends on py-common private internals to align its duplicate pre-check

**File:** `services/project-management/src/project_management/commands.py:172-180, 256-284`
**Owner:** backend-developer

**Problem.** The async duplicate pre-check calls `gateway._ensure_decorated()` (private) and re-declares the gateway's `IdempotencyConfig` in `_gateway_config()` (`event_key_jmespath`, `raise_on_no_idempotency_key`, `expires_after_seconds=86400`) so the pre-check reads the records the gateway writes. If py-common's gateway config changes (e.g. retention, hash function, key field), the pre-check silently diverges. The failure is safe — the gateway's own `IdempotencyAlreadyInProgressError` -> wait-loop still guarantees at-most-once — but the `outcome=duplicate` fast path would stop firing and the docstring's shared-record claim (see RC-1) becomes even more misleading.

**Why it matters.** Maintainability: a service module should not reconstruct a shared library's internal configuration. This is exactly the kind of coupling that rots.

**Suggested fix.** Expose a public seam in py-common — e.g. `IdempotencyGateway.peek_duplicate(principal, resolved_key) -> dict | None` that does the pre-check internally — and have `commands.py` call it. Alternatively, at minimum, add a test asserting `_gateway_config()` equals the gateway's built config (pins the divergence).

---

## What was done well

- **State machine correctness:** the TMF646 lifecycle, the reschedule-only-while-`initialized` gate (ADR-0018) and terminal-state rejection are pure, in-transaction-validated, and guarded by `AND status = %s` on every write; the concurrent-transition re-validation paths are defensive and correct.
- **Outbox discipline:** exactly one event per effect, zero for rejected changes — the outbox row is written only inside the successful transaction; publish failures are absorbed post-commit with the sweeper as the recovery layer (retry ownership in one layer).
- **Scoping:** per-item Cedar decisions before any aggregation (R8), ICA-09 row-filtering on collections, fail-closed 503, and the `_scoped` defence-in-depth re-assertion in the pure aggregation functions.
- **Threat-model closure:** R1 closed on both sides (CDK no-`SendMessage` + fail-closed consumer + pinned trust-invariant test); R7/R11 honoured (plain-text render, control-char stripping, Pydantic length caps); R5/R6 honoured (presign after decision, server-generated UUID keys, URL never logged); R3 honoured (closed payloads, `created_by`/`by` from the verified `sub` only).
- **Contract conformance:** closed create/patch payloads, `readOnly` scoping keys, required `Idempotency-Key` parameter, `X-Total-Count`/`X-Result-Count`, `fields=` allow-lists with identity+required survival, TMF `Error` everywhere, AsyncAPI create-event body `$ref`-ing the OpenAPI `Appointment` schema (no drift).
- **DSQL hygiene:** parameterized SQL only, typed filter/sort columns, `CREATE INDEX ASYNC`, no sort order on index keys (m-0756 lesson applied in 0028), jsonb only for opaque payloads.
- **Tests:** behaviour-asserting, error-path-covered, deterministic; the m-0200 caller-injection fix is the right pattern and does not mask a real scoping issue (answers below).

---

## Answers to the test-engineer's review-request (m-0942)

1. **Fixture ordering (contract + security modules):** sound. `_isolate_operation_state` (fresh DSQL + emptied idempotency table) and `_active_caller_injection` (per-test re-application of the PM caller injection) are both autouse and independent; the module-scoped moto fixture wraps them. The fix addresses the m-0200 last-imported-harness-wins gap test-side and does not mask a production scoping issue — the production seams (`deps.set_*`) are per-process and the handlers read the caller contextvar, which the injection sets correctly.
2. **Restated scoping scenarios mapped to #6 regression tests:** acceptable. The spec delta restates the requirement; the regression tests exercise the same observable behaviour, and the matrix is transparent about the mapping. Design §10 does not require re-testing restated scenarios.
3. **npm-audit disposition (justified, not fixed):** acceptable. Verified pre-existing at the merge-base, confined to dev/build tooling, and the only remedy is a breaking downgrade of the AGENTS.md-pinned OpenSpec CLI. Tracked for the infra owner via m-0941.
4. **DeployedCedarSemantics split:** acceptable. The faithful deployed-policy stand-in drives the API matrix; the real-engine (cedarpy) verification exists as the sibling module's test (skipped without cedarpy). This matches the m-0015 lesson's intent (verify against deployed-policy semantics, not a hand-rolled allow-list).
5. **Cross-test-module import (`DeployedCedarSemantics`):** acceptable as-is (nit: moving it to a shared conftest would be cleaner, but the coupling is test-only and explicit).

---

## Notes (no action required)

- **Migration numbering:** design §2 says 0009-0016; the delivered migrations are 0021-0028 because #6 occupies 0001-0020. The implementation is correct (numbering continued); the design text is stale — already tracked by backend-developer's challenge m-0927 (owner: technical-designer, design touch).
- **Design §2 `generated_at DESC` index:** delivered as an ascending `(customer_project_id, generated_at)` index served via backward scan (m-0756) — correct; tracked by m-0926.
- **Idempotency verbs on the consumer role:** all five verbs granted (m-0928 handled build-side; design §7 wording correction is technical-designer's).
- **`command_consumer` Powertools dimension warnings:** the per-message `add_dimension("outcome", ...)` pattern matches #6's `consumer.py` — pre-existing platform pattern, not a new defect.

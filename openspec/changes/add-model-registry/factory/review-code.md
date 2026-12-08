# Code review — add-model-registry (build: backend groups 1–5 + infra group 6)

Reviewer: code-reviewer · Date: 2026-12-08 · Branch: `change/add-model-registry` (HEAD 80233dd)

Inputs reviewed: `design.md` (D1–D12, R1–R5), `specs/model-registry/spec.md`,
`factory/threat-model.md` (T-1…T-12, R2/R3 build-verify), `contracts/openapi/model-registry.yaml`,
`contracts/asyncapi/model-registry.yaml`, `services/model-registry/{src,migrations,outbox,tests}/`,
`infra/lib/model-registry-stack.ts` + the task-6.1 additive entries (918121f), AGENTS.md §8,
`galaxy-adk-agents` skill. Board: no open threads addressed to code-reviewer at start.

## Verdict

**CHANGES_REQUESTED** — 1 major, 3 minor, 2 nit.

## Summary

The delivery is high quality overall: parameterized SQL throughout, guarded state updates,
UniqueViolation correctly not retried and mapped to a naming 409, outbox parity proven by test,
fail-closed Cedar, least-privilege IAM with scoped secret grants and no `events:PutEvents`,
correlation propagated through HTTP/events/audit, cycle-safe fallback walk with a visited set,
three distinguishable resolution failures, and the R2/T-2 credential-hygiene obligations met
(sentinel caplog tests, in-memory-only value, fixed reasons, `del value` after the probe).
190 unit tests pass (re-run: `uv run pytest services/model-registry/tests` — 190 passed).

The one major finding is on the component's single highest-risk path (the connectivity probe,
R2/T-2/T-4): the SSRF guard validates the resolved IPs but the production transport then
connects **by hostname**, re-resolving DNS at connect time — the integration-hub pinned-client
pattern that D12 says to reuse pins the *validated IP* at connect time, and this implementation
does not. The guard can therefore be bypassed by DNS rebinding, the exact threat D12 names.

## Findings

### review-code-1 — MAJOR — SSRF guard does not pin the validated IP (DNS-rebinding TOCTOU)

- **File:** `services/model-registry/src/model_registry/domain.py:572-592` (`_pinned_transport`),
  called from `domain.py:682-688` (`test_profile_connectivity`).
- **Problem:** `test_profile_connectivity` runs the guard (`_parse_provider_url` +
  `_resolve_and_validate`, which validates every resolved IP), then calls the transport. The
  production transport `_pinned_transport` re-parses, re-resolves (validating again) and then
  connects with `http.client.HTTPSConnection(host, port, ...)` — i.e. it connects **by hostname**,
  triggering a third DNS resolution at connect time. The IP validated by the guard is never the
  IP connected to.
- **Why it matters:** D12 explicitly says the probe "reus[es] the integration hub's pinned-client
  guard pattern", and the delivered integration-hub pattern (`services/integration-hub/src/
  integration_hub/ssrf.py:215-252`, `_open_pinned_socket` + `_PinnedHTTPSConnection`) connects to
  the **validated IP** with SNI = hostname, precisely to close "the DNS-rebinding TOCTOU: the OS
  cannot re-resolve between check and connect". Threat T-4's build-verify carries that pattern.
  With rebinding, an admin-supplied (or compromised) `baseUrl` whose DNS answers a public IP to
  the guard and `169.254.169.254` to the connect defeats the guard — the exact threat D12 exists
  to stop ("a compromised or mistaken admin input could reach the instance metadata service").
  Secondary effect: if the second resolution returns a *blocked* IP, `SsrfBlockedError` (not an
  `OSError`/`HTTPException`) escapes `test_profile_connectivity`'s except clauses and surfaces as
  a contained-500 instead of an `unhealthy` result. No test exercises `_pinned_transport`
  (every test injects the `transport` seam), so the gap is untested.
- **Suggested fix:** make the production transport connect to the validated IP: resolve +
  validate once, open a socket to the validated IP (`socket.AF_INET6 if ":" in ip else
  AF_INET`), wrap with `ssl.create_default_context().wrap_socket(sock,
  server_hostname=host)` and serve the request over it with Host/SNI preserved — the
  integration-hub `_open_pinned_socket` + `_PinnedHTTPSConnection` pattern, copied locally
  (model-registry cannot import integration-hub). Fold the guard into the transport (one
  resolution, not three) and add a test where the resolver returns a different IP on the second
  call, asserting the socket is never opened against the unvalidated address.
- **Owner:** backend-developer.

### review-code-2 — MINOR — `GALAXY_MODEL_SECRET_PREFIX` and `GALAXY_OUTBOX_TABLE` are dead config

- **File:** `services/model-registry/src/model_registry/config.py:63-71` (`model_secret_prefix()`
  never called); `domain.py:267,270` (`validate_secret_reference` hardcodes the default prefix);
  `events.py:63` (`OUTBOX_TABLE` constant ignores `GALAXY_OUTBOX_TABLE`); stack sets both env
  vars (`infra/lib/model-registry-stack.ts:205,208`).
- **Problem:** the stack sets `GALAXY_MODEL_SECRET_PREFIX` (design §11: "scopes the
  secret-reference validation + test") and `GALAXY_OUTBOX_TABLE`, but the service never reads
  either: validation always uses the hardcoded `"galaxy-model-"` default and the outbox table is
  the hardcoded constant.
- **Why it matters:** behavior is equivalent today (the defaults match the stack values), but the
  design says the env var scopes validation; an operator changing the prefix would silently get
  no effect, and the unwired seam is misleading.
- **Suggested fix:** wire `config.model_secret_prefix()` into `validate_profile_fields` →
  `validate_secret_reference` (the function already accepts a `prefix` parameter), and read the
  outbox table from the env with the constant as default — or drop the env vars/config function
  and record the constants as the single source.
- **Owner:** backend-developer.

### review-code-3 — MINOR — Cedar resource strings drift from the identity stack's reference schema

- **File:** `services/model-registry/src/model_registry/profiles.py:59` and
  `resolution.py:23` (`resource="ModelRegistry"`); `audit.py:27` (`resource="RegistryAudit"`);
  vs `infra/lib/identity-stack.ts` (918121f): entity types `ModelProfile` / `AgentModelBinding` /
  `ModelRegistryAudit`, `readModelRegistry` appliesTo `['ModelProfile', 'AgentModelBinding']`.
- **Problem:** the code passes resource strings (`ModelRegistry`, `RegistryAudit`) that do not
  exist in the delivered reference schema, and the identity-stack comment claims "the reference
  schema matches the code".
- **Why it matters:** harmless today (`validationSettings.mode: 'OFF'` — decisions are enforced
  at decision time, not schema-validated), but enabling STRICT later would fail validation for
  exactly these decisions, and the drift makes the reference schema untrustworthy.
- **Suggested fix:** align the code's `resource=` strings with the schema entity types (or add
  the missing entity types in the identity stack) — one side or the other, consistently.
- **Owner:** backend-developer (code side; devops-engineer if the schema side changes).

### review-code-4 — MINOR — read-modify-write outside the mutation transaction (state + patch)

- **File:** `services/model-registry/src/model_registry/profiles.py:457-464` (`_set_state` reads
  the row, checks the target state, then updates unconditionally in a second transaction);
  `profiles.py:304-335` (`patch_model_profile` reads, merges + validates outside, updates inside).
- **Problem:** the state check / merge validation happens in a separate transaction from the
  write, and `repository.set_profile_state` has no guard on the current state.
- **Why it matters:** concurrent admin mutations can interleave: two concurrent deactivates both
  pass the "already inactive" check → two audit rows + two events for one logical transition; a
  concurrent patch can make the audit's `changed_fields` (computed from the stale read)
  misreport. Low-frequency admin operations, so the window is small — but the fix is cheap.
- **Suggested fix:** re-read inside the mutation transaction and guard the UPDATE
  (`UPDATE … SET state = %s WHERE id = %s AND state = %s` with the expected old state; a
  zero-rowcount result is the 409), or recompute the audit diff from the row read inside the
  transaction.
- **Owner:** backend-developer.

### review-code-5 — NIT — probe result href points at a non-existent route

- **File:** `domain.py:606` — `href: /tmf-api/modelRegistryManagement/v1/modelProfile/{id}/testResult`
  addresses no route (the router has no `testResult` resource).
- **Why it matters:** a reference identifier that resolves to a 404 can confuse API consumers and
  generated clients.
- **Suggested fix:** point the href at the profile resource (the probe mutates nothing) or
  document the convention.
- **Owner:** backend-developer (follow-up, non-blocking).

### review-code-6 — NIT — the SSRF guard runs twice in production

- **File:** `domain.py:671-673` (guard in `test_profile_connectivity`) + `domain.py:578-579`
  (guard again inside `_pinned_transport`).
- **Why it matters:** redundant DNS resolution work on the one path that must be bounded; also
  widens the rebinding window (see review-code-1).
- **Suggested fix:** fold into the transport fix for review-code-1 (one resolve-validate-pin per
  probe).
- **Owner:** backend-developer (follow-up, non-blocking).

## What was done well

- **Repository:** parameterized SQL only; the PATCH SET clause is built from a static column map,
  never user input; the outbox publish mark is the conditional
  `UPDATE … WHERE published_at IS NULL` (OCC-safe); `UniqueViolation` propagates un-retried and
  is mapped to a naming 409 outside the aborted transaction; delete-protection checks run inside
  the mutation transaction and name the referencing records.
- **Domain:** the cycle-safe fallback walk is bounded by a visited set and reports the cycle;
  the three resolution failures are distinguishable by status **and** reason; the audit diff
  stringifies reference identifiers only; `assert_no_secrets` guards both audit and outbox
  payloads before the row is written.
- **R2/T-2 obligations met:** the credential value is fetched in memory only, travels only in the
  request header, is never logged/echoed/persisted/returned (sentinel caplog tests), the probe
  reasons are a fixed set, the profile record is untouched, and the value is dropped after the
  probe. Resolution returns ARN/config only (R3 obligation met).
- **Events:** one EventSpec per mutation, written in the same transaction, `order_id=None`
  (non-order), correlation id carried, published after commit with failure absorbed +
  `PublishFailures` metric + sweeper recovery; the outbox DDL parity with `OUTBOX_DDL` is proven
  by a real guard test.
- **M2M:** the client secret is read at run time, never logged/cached/returned; the error path
  never echoes the request; matches the party-account pattern (stdlib logger included).
- **Infra:** least-privilege IAM (scoped secret grants with documented IAM5 suppressions, no
  `events:PutEvents`, no S3/SQS/VPC/always-on), the publish binding placed to avoid the CFN
  cycle (factory-confirmed), additive platform entries with jest coverage, documented cdk-nag
  suppressions.
- **Tests:** 190 pass (re-run verified); they assert behavior (status + reason + sentinel
  absence), cover error paths (dangling secret, inaccessible secret, cycle, duplicate, non-admin
  403 with no side effect), and are deterministic (injected seams).

## Handoff

```handoff
status: CHANGES_REQUESTED
change: add-model-registry
stage: review-code
agent: code-reviewer
summary: The model-registry build is high quality — parameterized SQL, fail-closed Cedar, scoped IAM, transactional outbox with parity guard, and the R2/T-2 credential-hygiene obligations met with sentinel tests (190 pass, re-run verified). One major finding: the connectivity probe's SSRF guard validates resolved IPs but the production transport connects by hostname (re-resolving at connect time), so the integration-hub pinned-client pattern D12 requires is not actually implemented and DNS rebinding defeats the guard on the component's highest-risk path. Three minors (dead GALAXY_MODEL_SECRET_PREFIX/GALAXY_OUTBOX_TABLE config, Cedar resource-string drift vs the identity schema, read-modify-write outside the mutation transaction) and two nits follow.
artifacts:
  - openspec/changes/add-model-registry/factory/review-code.md
issues:
  - id: review-code-1
    severity: major
    owner: backend-developer
    detail: domain.py:572-592 _pinned_transport connects by hostname after validating resolved IPs — no IP pinning; DNS-rebinding TOCTOU defeats the SSRF guard (D12/T-4); reuse the integration-hub _open_pinned_socket/_PinnedHTTPSConnection pattern and add a rebinding test.
  - id: review-code-2
    severity: minor
    owner: backend-developer
    detail: GALAXY_MODEL_SECRET_PREFIX (config.model_secret_prefix) and GALAXY_OUTBOX_TABLE are set by the stack but never read; wire them or drop them.
  - id: review-code-3
    severity: minor
    owner: backend-developer
    detail: resource="ModelRegistry"/"RegistryAudit" in profiles.py/resolution.py/audit.py do not exist in the identity-stack reference schema (ModelProfile/AgentModelBinding/ModelRegistryAudit); align before STRICT validation.
  - id: review-code-4
    severity: minor
    owner: backend-developer
    detail: _set_state and patch_model_profile read-modify-write across two transactions with no state guard; concurrent admin mutations can duplicate events/audit or misreport changed_fields.
questions: []
next: factory
```

---

# Cycle 2 — fix-batch verification (2026-12-08)

**Verdict: PASS.** All five findings (review-code-1/SEC-01, review-code-2/SEC-02,
review-code-3/test-3, review-code-4, test-1) verified fixed in-tree; no regressions.
The original build is not re-litigated.

## Per-finding verification

| Finding | Commit | Verified |
|---|---|---|
| review-code-1 / SEC-01 (SSRF DNS-rebinding TOCTOU, major) | c7019d7 | `_resolve_and_validate` now **returns** the validated IPs; `_pinned_transport` opens the socket against `ips[0]` via `_open_pinned_socket` (SNI/Host = hostname, `ssl.create_default_context()` cert verification preserved) — the OS cannot re-resolve between check and connect. `test_pinned_transport_connects_to_the_validated_ip_not_the_hostname` asserts the resolver runs **exactly once** and the socket is never opened against the rebinding answer (169.254.169.254); blocked-resolution pre-connect and contained-guard-failure (SsrfBlockedError → unhealthy `unreachable`, never a 500) also pinned. review-code-6 (double guard) folded in: the pre-guard runs only for the injected test transport. |
| test-1 / ST108 (changedFields:null, major) | b9477ff | `audit_entry_to_resource` **omits** `changedFields` when the column is NULL (contract declares it optional, `type: array`); entries with changes still carry the array. Handler-level test pins both directions (delete entry omits, create entry carries). |
| review-code-2 / SEC-02 (dead config, minor) | a358f4e | `GALAXY_MODEL_SECRET_PREFIX` is read via `config.model_secret_prefix()` and passed by both create and patch handlers into `validate_profile_fields(secret_prefix=...)`, scoping `validate_secret_reference`; `GALAXY_OUTBOX_TABLE` is read by `events.outbox_table()` (constant as default). Tests pin the scoping at domain, handler and env level. |
| review-code-3 / test-3 (Cedar resource drift, minor) | 7381176 | Handler `resource=` strings are now the identity-stack schema's **declared** entity types: profile reads/resolution → `ModelProfile`, binding reads → `AgentModelBinding`, audit reads → `ModelRegistryAudit` (infra/lib/identity-stack.ts:959-961; `readModelRegistry` appliesTo line 897). `test_cedar_resource_strings_match_the_identity_schema` pins all four recorded VP decisions — STRICT validation would pass. |
| review-code-4 (read-modify-write race, minor) | 30f28c0 | `set_profile_state` UPDATEs `WHERE id = %s AND state = %s` (expected_state; zero-rowcount = lost race) and `_set_state` re-reads **inside** the transaction to report the accurate 404 / 409-already-inactive / 409-conflict; `patch_model_profile` reads, validates and writes in **one** transaction so the audit diff comes from the in-transaction row (DSQL serializable isolation + bounded OCC retry). The fake UPDATE reports rowcount; `test_concurrent_deactivate_lost_race_is_409_with_single_transition` asserts the loser writes no second audit row or event. |

## Regression check (re-run, not trusted from the summary)

- `uv run pytest services/model-registry/tests` — **200 passed** (190 + 10 fix-pinning).
- `uv run --with cedarpy pytest tests/security/test_model_registry_security.py` — **21 passed** including the real-Cedar (cedarpy) matrix.
- Board threads m-0781..m-0787 answered in-thread with the evidence above and resolved (m-0806..m-0812); m-0789 (test-engineer review-request) answered.

## Residual (non-blocking, follow-up)

- review-code-5 (nit): the probe result's `href` — left as a non-blocking follow-up per the fix-batch note.

## Handoff (cycle 2)

```handoff
status: PASS
change: add-model-registry
stage: review-code
agent: code-reviewer
summary: Cycle-2 verification of the fix batch: all five findings genuinely fixed in-tree (SSRF IP-pinning closes the DNS-rebinding TOCTOU with a resolver-runs-once test; changedFields omitted when null; both env vars wired; Cedar resource strings match the identity schema's declared entity types; state transition guarded + patch single-transaction). 200 unit tests and the 21-test security suite (incl. the real cedarpy matrix) re-run green. Board threads m-0781..m-0787 answered and resolved. One nit (review-code-5, probe href) remains as a non-blocking follow-up.
artifacts:
  - openspec/changes/add-model-registry/factory/review-code.md
issues: []
questions: []
next: factory
```

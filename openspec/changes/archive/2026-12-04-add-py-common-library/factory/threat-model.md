# Threat Model — add-py-common-library

Stage: threat-model · Agent: security-reviewer · Date: 2026-12-04
Inputs: `proposal.md`, `design.md` (HLD + LLD), `specs/py-common/spec.md`, AGENTS.md §7/§8.5/§8.6.

**Scope note.** `galaxy_common` is a shared library, not a deployed component. It adds **no network edge, no deployed resource, no IAM role and no public endpoint** in this change; the sample handler is test-only. The threat surface is therefore (a) the code paths every future component will inherit, (b) the data the library persists (idempotency records, outbox rows) and publishes (event envelopes), and (c) the test fakes shipped in the production distribution. Findings are design-level gaps that must be fixed in `design.md` before build, because ~15 services will inherit whatever the library ships.

---

## 1. Assets and data classification

| Asset | Where it lives | Classification | Notes |
|---|---|---|---|
| Model API keys, DB passwords, connector credentials | AWS Secrets Manager only | **Secret** | Library must never read/store/log values; only ARN references (§8.5). Design complies: no secret-reading code exists. |
| Customer/order data (TMF resource fields) | DSQL domain tables, event payloads, idempotency-stored responses | **Confidential** (later components classify) | Library introduces no PII itself, but it *stores and replays* response bodies (idempotency) and *publishes* resource fields (outbox) — both are data-at-rest/at-movement surfaces. |
| Idempotency records (status + serialized response body) | DynamoDB `galaxy-idempotency`, TTL 24 h | **Confidential** | Contains full API response bodies. Access-controlled by IAM (later change), encrypted at rest by AWS defaults. |
| Outbox rows (full CloudEvents envelope in `payload` jsonb) | DSQL, per component | **Confidential** | Guarded by `assert_no_secrets` before write. |
| Correlation ids | Logs, envelopes, response headers | **Internal** | Caller-influenced — see TM-02. |
| Log records | CloudWatch Logs | **Internal** | Redaction filter applied; pattern-based (accepted limitation, TM-03). |

## 2. Trust boundaries and entry points

| Boundary | In this change? | Assessment |
|---|---|---|
| Public APIs / CPQ M2M / callbacks & webhooks | **None.** No deployed endpoint; no callback receiver. | n/a. Callback spoofing and SSRF-via-registry checks do not apply (integration-hub territory, later change). |
| Integration hub outbound calls / simulators | None. | n/a. |
| Agents / MCP tools / UIs | None. | n/a. No prompt-injection or tool-overreach surface. |
| **Caller-supplied request data** (future handlers via `tmf_handler`): headers (`X-Correlation-Id`, `Idempotency-Key`, `Authorization`), body, natural keys | **Yes — the library's real boundary.** Every future component's inbound data flows through the factory. | Primary attack surface. See TM-01, TM-02, TM-04. |
| **Outbound edges**: DSQL (IAM auth), DynamoDB (idempotency), Lambda async invoke, (later) EventBridge | Yes, as code paths; faked in tests. | DSQL/DynamoDB are fixed AWS endpoints, not caller-controlled. `invoke_async(function_name)` is component-code-controlled — must never receive request-derived input (TM-06). |
| **Test fakes** (`galaxy_common.testing`) shipped in the production distribution | Yes. | Risk of fakes leaking into production wiring (TM-05). |
| **DSQL connection / IAM auth** | Yes (`DsqlConnectionProvider`). | Connector auto-generates/refreshes IAM tokens; library never handles tokens or passwords. Compliant. Minor cache-key note (TM-07). |

## 3. STRIDE analysis per module

### 3.1 `observability` (correlation, logging, async helpers)

| # | Threat | Element | L / I | Mitigation required | Design covers? |
|---|---|---|---|---|---|
| S-1 | **Spoofing**: caller forges `X-Correlation-Id` to impersonate another trace, poison log searches, or attribute failures to another request | header → `resolve_correlation_id` | M / L | Validate inbound id: bounded length, restricted charset (e.g. UUID or `[A-Za-z0-9._-]{1,64}`); fall back to generated id when invalid. Echo only the validated value. | **No** — design inherits any header value verbatim into logs, the response header and the event envelope extension. → **TM-02 (major)** |
| T-1 | **Tampering / log injection**: correlation id containing newlines, control chars or huge payloads floods or corrupts CloudWatch JSON lines | `CorrelationFilter`, log records | M / L | Same validation as S-1. Powertools' JSON formatter escapes strings (limits JSON-structure injection), but unbounded length and control characters remain. | **No** → folded into **TM-02** |
| I-1 | **Information disclosure**: exception detail logged with `exc_info` may embed connection strings or credential fragments | contained-500 path | L / M | Full detail is logged (correct for diagnosis) but must pass the redaction filter — it does, since the filter is attached to the Powertools handler and masks `key=value` / `"key": "value"` shapes in `record.msg` and sensitive extras. Accepted. | **Yes** (secrets module + factory logging rule) |
| R-1 | **Repudiation**: actions untraceable | all | — | Every record carries `correlation_id` by construction (filter generates one when no context); events carry `correlationid`; async invocations stamp/restore. Sufficient for a showcase. | **Yes** |
| D-1 | **DoS**: unbounded correlation id inflates log storage | logging | L / L | Length cap (TM-02). | **No** → TM-02 |

### 3.2 `tmf` (resource + error models, status mapping)

| # | Threat | Element | L / I | Mitigation required | Design covers? |
|---|---|---|---|---|---|
| I-2 | **Information disclosure**: unexpected exceptions leak stack traces, SQL fragments, config into responses | contained 500 | M / H | Catch-all → TMF-shaped 500 with fixed generic message; `TmfError` has no field that can carry exception text; full detail only in logs with correlation id. This closes RC-02 as a library guarantee. | **Yes** — assessed: the contained-500 path does **not** leak internals. The fixed `message="Internal service error"` and the field-limited `TmfError` make accidental leakage structurally impossible. |
| T-2 | **Tampering**: error `code`/`reason` overridden to mislead clients | `TmfApiError` | L / L | Status mapping is fixed; components may override code/reason but never the status. Acceptable. | **Yes** |
| S-2 | **Spoofing**: library shapes 401/403 but enforces nothing | error model | — | Authn/authz is change 3 (`add-identity-access`); library only shapes errors. Correctly scoped. | **Yes** (explicit non-goal) |

### 3.3 `db` (DSQL access, OCC retry, migrate)

| # | Threat | Element | L / I | Mitigation required | Design covers? |
|---|---|---|---|---|---|
| T-3 | **Tampering / SQL injection**: string-built SQL | `transaction()`, helpers | M / H | Parameterized `(sql, params)` tuples only; no string-building path in the library; table names validated against `^[a-z_][a-z0-9_]*$` and never user input. | **Yes** |
| D-2 | **DoS**: retry storm on persistent conflicts | OCC retry | M / M | Bounded at 5 attempts, full jitter, cap 2 s, exhaustion → TMF 503. `is_retryable` matches on sqlstate/diag attributes, not message strings (no false-positive retry amplification). | **Yes** |
| I-3 | **Information disclosure**: IAM auth tokens or credentials in connection handling | `DsqlConnectionProvider` | L / H | `aurora-dsql-python-connector` auto-generates and refreshes IAM tokens; the library never handles tokens, passwords or secret values (§8.5 compliant). Cached connection discarded on `OperationalError`. | **Yes**, with minor note: module-level cache keyed by `(host, user)` omits `region` — two configs differing only by region would share a connection. → **TM-07 (minor)** |
| R-2 | **Repudiation**: schema changes unattributed | `migrate()` | L / L | `schema_migrations` table records version + applied_at. Adequate. | **Yes** |

### 3.4 `events` (outbox, envelope, Publisher)

| # | Threat | Element | L / I | Mitigation required | Design covers? |
|---|---|---|---|---|---|
| I-4 | **Information disclosure**: a secret reaches the bus via an event payload | `OutboxWriter.write` | M / H | `assert_no_secrets(payload)` runs **before** any row is written and raises `SecretLeakError` — fail-closed, so a suspicious payload is never stored nor published. The future sweeper replays stored rows verbatim, and every row passed the guard, so the guard covers the whole publish path. | **Yes**, with coverage caveat: pattern set misses AWS *secret access keys* (40-char base64) and high-entropy values → **TM-03 (minor)** |
| T-4 | **Tampering**: orphaned or duplicated events (state changed without event, or vice versa) | outbox transaction | M / M | Outbox row inserted inside the caller's transaction (same connection); rollback leaves neither. `eventId` is generated once and is both envelope `id` and payload `eventId`, giving change-4 consumers a stable dedupe key (DLQ-replay safety is therefore *designed in* for later). | **Yes** |
| S-3 | **Spoofing**: forged event envelopes | envelope builder | — | No bus exists in this change; envelope `source = urn:galaxy:<component>` is component-controlled, not caller-controlled. Bus authentication is change 4. | **Yes** (scoped) |
| D-3 | **DoS**: unbounded outbox growth | outbox table | L / L | `published_at` index reserved for the change-4 sweeper; retention is a later-change concern. Acceptable for a library convention. | **Yes** (deferred, noted) |

### 3.5 `idempotency` (key resolution, DynamoDB store, wait loop)

| # | Threat | Element | L / I | Mitigation required | Design covers? |
|---|---|---|---|---|---|
| I-5 | **Information disclosure — cross-caller replay**: caller B submits the same `Idempotency-Key` value as caller A on the same handler and receives **A's stored response body** (another customer's order data). Keys are caller-supplied strings; nothing scopes them to the submitting principal. | `resolve_idempotency_key` + key stamping | M / **H** | Scope the resolved key to the authenticated principal when available (e.g. prefix `{handler}#{principal_id}#{hash(key)}`; principal from the Cognito/JWT claims once change 3 lands, and a documented requirement that `Idempotency-Key` values be unguessable per-caller UUIDs until then). Also add a contract test: two different principals, same key → independent results. | **No** — the design's key is `{handler_name}#{hash(resolved_key)}` with no caller dimension. → **TM-01 (major)** |
| I-6 | **Information disclosure**: a secret inside a response body is persisted to DynamoDB and replayed to duplicates | stored response | L / M | Run `assert_no_secrets` on the serialized body **before** the store write (fail-closed, same treatment as the outbox), or explicitly document that handlers must not return secrets and that the guard does not cover this path. Contract tests cover logs/errors/events but not stored idempotency bodies. | **No** → **TM-04 (minor)** |
| T-5 | **Tampering**: concurrent duplicates double-execute side effects | wait loop + conditional write | M / H | Powertools conditional `PutItem` (IN_PROGRESS lock) + library wait loop + DSQL unique-index backstop (23505 → 409 `AlreadyProcessed`) after record expiry. Layered correctly; "different keys are independent" falls out of the hash. | **Yes** |
| D-4 | **DoS**: wait-loop exhaustion / table growth | wait loop, TTL | L / M | Bounded wait (30 s default) → 503 `CommandInProgress`; TTL 24 h; size guard 256 KB with metric. Adequate. | **Yes** |
| R-3 | **Repudiation**: replayed response carries the *original* request's correlation id | response shaping | L / L | Design overwrites `X-Correlation-Id` with the current request's id on replay — correct; the replay is logged under the current correlation id. | **Yes** |

### 3.6 `secrets` (redaction filter, payload guard)

| # | Threat | Element | L / I | Mitigation required | Design covers? |
|---|---|---|---|---|---|
| I-7 | **Information disclosure**: novel secret shapes evade pattern-based redaction/guard | `RedactionFilter`, `SECRET_VALUE_PATTERNS` | M / M | Accepted limitation (HLD Risks) — but the pattern set should at least cover AWS *secret access keys* (`[A-Za-z0-9/+=]{40}` context-anchored) alongside access-key *ids*, and the limitation must stay recorded. Layering (never log raw events/headers; error model has no exception-text field; secrets only by ARN) is the real defense and is sound. | **Partially** → **TM-03 (minor)** |
| T-6 | **Tampering**: guard silently downgraded to a warning | `assert_no_secrets` | L / H | Design specifies **raise** (`SecretLeakError`) before any row write — fail-closed. Keep it that way in build; security review will verify. | **Yes** |

### 3.7 `handler` factory (wiring)

| # | Threat | Element | L / I | Mitigation required | Design covers? |
|---|---|---|---|---|---|
| I-8 | **Information disclosure**: request body/headers logged | factory logging | M / M | Factory logs method + path only, never body or headers. Compliant. | **Yes** |
| T-7 | **Tampering**: failed command consumes its idempotency key (lockout) | wiring order | L / M | Unmapped exceptions propagate through the Powertools decorator, which deletes the IN_PROGRESS record — a failed command does not burn its key. Correct ordering consequence, documented. | **Yes** |
| S-4 | **Spoofing**: parse failures answered with detail | event parsing | L / L | Parse failure → 400 `InvalidInput`, generic. Compliant. | **Yes** |

### 3.8 `testing` module (fakes shipped in the distribution)

| # | Threat | Element | L / I | Mitigation required | Design covers? |
|---|---|---|---|---|---|
| T-8 | **Tampering / silent data loss**: a component wires `FakeExecutor` or `InMemoryPublisher` into a production path (events vanish, no store writes) because the fakes ship in the same importable distribution | `galaxy_common.testing` | M / H | Document `testing` as test-only in the README and module docstring; recommend a separate optional-dependency extra (`galaxy-common[testing]`) or an import-time `UserWarning` when the module is imported outside a test context (`PYTEST_CURRENT_TEST` absent). Code review must grep service code for `galaxy_common.testing` imports. | **No** — design ships fakes in the main distribution with no guard or warning. → **TM-05 (minor→major boundary; kept minor because nothing is deployed here and review can catch it, but the fix is cheap and should land in the design now)** |

### 3.9 Sample handler

Test-only, not deployed, all edges faked/moto'd. No new surface. Its `SAMPLE_FORCE_BOOM` flag is env/body-driven but only exists in the test workspace. **No findings.**

## 4. Galaxy-specific checks (AGENTS.md §8.6 checklist)

| Check | Result |
|---|---|
| SSRF via registry URLs | **n/a** — no outbound HTTP to registered hosts in this change. `invoke_async` targets a fixed Lambda ARN from component code; must never receive request-derived input (recorded as TM-06 guidance for build). |
| Callback spoofing (HMAC/OAuth, replay) | **n/a** — no callback endpoints. Envelope `eventId` dedupe key is designed in for change 4. |
| IDOR / PM-customer scoping | **n/a** here; owned by change 3. Note for change 3: the idempotency key **must** gain a principal dimension (TM-01) when authn lands. |
| Prompt injection / agent tool overreach | **n/a** — no agents or MCP tools. |
| Secrets in step results / logs / events | No durable executions here. Logs: redaction filter + never-log-body rule. Events: fail-closed `assert_no_secrets`. Idempotency-stored bodies: **gap** (TM-04). Secrets-by-ARN-only: **compliant** — no secret-reading code exists anywhere in the design. |
| Mass assignment in TMF PATCH | **n/a** — no PATCH surface; handlers validate via their own Pydantic models. |
| DLQ replay safety (idempotency) | Envelope `eventId` is stable and duplicated into the payload, so change-4 consumers can dedupe replays. Consumers are required to be idempotent (§2.4) — convention set correctly. |
| Parameterized SQL only | **Yes** — no string-building path; table-name regex. |
| `eval`/`exec`, unsafe deserialization, JSONata | None present. `json.dumps`/`json.loads` on trusted internal structures only. |
| Dependency surface | New lock surface (powertools, pydantic, psycopg, cloudevents, boto3, moto) — `pip-audit` required at build (§8.6); design commits to it. |

## 5. Findings

| ID | Severity | Area | design.md location | Issue | Required fix | Owner |
|---|---|---|---|---|---|---|
| **TM-01** | **major** | idempotency | LLD `idempotency` (key stamping) + `handler` wiring order 3 | Idempotency keys are caller-supplied strings with no caller dimension: `{handler}#{hash(key)}`. Two different callers presenting the same key value receive each other's stored response bodies — a cross-tenant data leak that every future component inherits. | Scope the resolved key to the authenticated principal: prefix with the caller identity (JWT `sub`/client id) when present; until change 3 lands, document that `Idempotency-Key` must be an unguessable per-caller UUID and that the factory will add the principal dimension in change 3 (record it as a binding follow-up). Add a contract test: two principals, same key → independent results. | technical-designer |
| **TM-02** | **major** | observability | LLD `observability` (`resolve_correlation_id`) | Inbound `X-Correlation-Id` is taken verbatim: unbounded length, control characters and arbitrary content flow into every log record, the response header and the event envelope extension (log flooding/injection, storage abuse). §8.6 requires validation of all input. | Validate the inbound header: bounded length (≤ 64 chars recommended) and restricted charset (UUID or `[A-Za-z0-9._-]+`); on mismatch, generate a fresh id (log the rejection at debug with the *rejected value redacted*). Apply the same validation in `restore_correlation` for envelope/async-payload ids. | technical-designer |
| TM-03 | minor | secrets | LLD `secrets` (`SECRET_VALUE_PATTERNS`) | Pattern set covers AWS access-key *ids*, bearer tokens and key=value shapes, but not AWS *secret access keys* (40-char base64) or other high-entropy credential shapes; redaction is best-effort by design. | Add a secret-access-key pattern; keep the accepted-limitation note in Risks; ensure the contract test includes a 40-char base64 fixture. | technical-designer |
| TM-04 | minor | idempotency | LLD `idempotency` (size guard paragraph) | Stored response bodies are not passed through `assert_no_secrets`; a handler that returns a secret in its body persists it to DynamoDB and replays it to duplicates. | Run `assert_no_secrets` on the serialized body before the store write (fail-closed, consistent with the outbox guard), or explicitly document the gap and add a handler-author rule. | technical-designer |
| TM-05 | minor | testing | LLD module layout (`testing.py` shipped in main distribution) | Fakes (`FakeExecutor`, `InMemoryPublisher`) are importable from the production package; a component could wire them into a real path and silently lose events/writes. | Mark `testing` test-only in README/docstring; prefer a `[testing]` extra or an import-time warning outside test contexts; code review greps for `galaxy_common.testing` imports in service code. | technical-designer |
| TM-06 | minor | observability | LLD `observability` (`invoke_async`) | `function_name` is a free parameter; if any future component derives it from request input, that is an invocation-injection vector. | Add a design note: `function_name` must be a compile-time constant per call site, never request-derived; security review will verify at code stage. | technical-designer |
| TM-07 | minor | db | LLD `db` (`DsqlConnectionProvider`) | Module-level connection cache keyed by `(host, user)` omits `region`; configs differing only by region would share a connection. | Include `region` in the cache key. | technical-designer |

## 6. Mitigations verified as already designed (no action)

- Contained-500 path leaks no internals (fixed generic message, field-limited `TmfError`, detail only in logs) — **verified**.
- Outbox guard is fail-closed and runs before any row write; sweeper replay path is covered because every stored row passed the guard — **verified**.
- Secrets-by-ARN-only: no code path reads, stores or logs secret values — **verified**.
- Parameterized SQL only; no string-building path; table-name regex — **verified**.
- Bounded OCC retry with attribute-based (not message-based) retryable detection — **verified**.
- Idempotency: conditional-write lock, bounded wait, unique-index backstop, TTL, size guard, key-not-burned-on-failure ordering — **verified** (except the caller-scoping gap, TM-01).
- Correlation echoed on replay uses the *current* request's id — **verified**.
- DSQL IAM tokens handled entirely by the connector; library never touches credentials — **verified**.

## 7. Re-verification (2026-12-04, cycle 2)

The revised `design.md` (with its "Threat-model closure" table) was re-checked against the design **body text**, not just the closure table. Each finding verified closed:

| Finding | Verified closure in revised design | Status |
|---|---|---|
| **TM-01** (major) | `idempotency` → new "Principal scoping" subsection: effective key `{handler}#{principal}#{hash(resolved_key)}`; principal resolved from the **verified** API Gateway authorizer JWT claims (`sub` / `client_id`), never a caller-writable header; pre-change-3 window uses `"anonymous"` with a documented unguessable-per-caller-UUID requirement; binding follow-up recorded for `add-identity-access` (verify claim extraction, do not regress the prefix); contract test `test_same_key_different_principals_independent` in the test matrix; wiring order step 3 and Security section updated. | **Closed** |
| **TM-02** (major) | `observability` → `CORRELATION_ID_RE = ^[A-Za-z0-9._-]{1,64}$`; `resolve_correlation_id` validates the inbound header and replaces invalid values with a fresh generated id, rejection logged at debug with the rejected value redacted (never echoed to logs, response header or envelope); `restore_correlation` applies the same validation to both async-payload and envelope-extension sources; two parameterized contract tests added (`test_invalid_header_replaced_with_fresh_id`, `test_restore_correlation_rejects_invalid_id`). | **Closed** |
| TM-03 | `secrets` → 40-char base64 AWS secret access key pattern added to `SECRET_VALUE_PATTERNS`, word-boundary anchored, deliberately broad with fail-closed rationale (false positive blocks the write — safe direction); Risks accepted-limitation note kept; fixtures/tests added (`test_secret_access_key_pattern`, credential fixture extended with a 40-char secret). | **Closed** |
| TM-04 | `idempotency` → new "Secret guard on stored bodies" subsection: `assert_no_secrets` runs inside the `@idempotent`-decorated function **before** Powertools persists the body; `SecretLeakError` propagates through the decorator (IN_PROGRESS record deleted → key not consumed, consistent with T-7) and maps to contained 500; test `test_secret_in_response_body_not_persisted` asserts nothing persisted and retry re-executes. | **Closed** |
| TM-05 | Module layout → `testing` marked test-only with three guards: `[testing]` optional-dependency extra (packaging section + `GALAXY_ALLOW_TESTING_IMPORT` env documented in Configuration), import-time `UserWarning` outside test contexts, code-review grep recorded in the security checklist; Test design hooks intro updated. | **Closed** |
| TM-06 | `observability` → `invoke_async` docstring rule: `function_name` MUST be a compile-time constant per call site, never derived from request input, event data or database rows; recorded in the Security section for code-stage verification. | **Closed** |
| TM-07 | `db` → `DsqlConnectionProvider` module-level cache key is now `(host, region, user)`. | **Closed** |

Notes for the code-stage security review (carry-forward checklist):
- Verify the principal-claim extraction reads only the verified authorizer context (`$context.authorizer.jwt.claims`), and that the `"anonymous"` fallback cannot be spoofed via a header once change 3 lands.
- Verify `assert_no_secrets` runs on the stored body *inside* the decorated function (before persistence), and that the broad 40-char pattern's fail-closed behavior is tested in both directions (blocks secrets, and the false-positive trade-off is documented, not silent).
- Grep service code for `galaxy_common.testing` imports and for request-derived `invoke_async` targets.

## 8. Verdict (final)

**PASS.** All seven findings (TM-01…TM-07, two major, five minor) are closed in the revised design and verified against the design body text. The library's security posture as designed — principal-scoped idempotency, validated correlation ids at every boundary, fail-closed secret guards on both publish and store paths, contained-500 error containment, parameterized-SQL-only data access, connector-managed IAM auth, and test-only fakes behind three guards — meets the threat-model bar for this change. The three carry-forward notes above are recorded for the code-stage review; none blocks build.
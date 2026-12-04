# Security review: add-py-common-library

Stage: review-security · Agent: security-reviewer · Date: 2026-12-04
Scope (per handoff): `packages/py-common/src/galaxy_common/**` (all modules) and `services/sample-handler/src/galaxy_sample_handler/app.py`, branch `change/add-py-common-library`. Baseline: AGENTS.md §8.5/§8.6, `factory/threat-model.md` (TM-01…TM-07 + three code-stage carry-forward notes).

## Verdict

**PASS** — no blocker or major findings. Three minors recorded (SEC-01…SEC-03), all owned by `backend-developer`, none blocking. All seven threat-model fixes verified landed in code; all three carry-forward notes verified (two by the test-engineer's `test_carryforward.py`, re-read and judged genuine, one by my own grep).

## Threat-model fixes verified in code

| Finding | Code evidence | Verified |
|---|---|---|
| **TM-01** principal-scoped keys | `idempotency.py:116-126` `build_effective_key` → `{handler}#{principal}#{sha256(resolved_key)}` (raw key never stored); `idempotency.py:129-153` `resolve_principal` reads **only** `requestContext.authorizer.jwt.claims` (`sub`/`client_id`, JSON-string claims handled), never headers; `"anonymous"` fallback only when no verified authorizer context. Carry-forward tests (`test_carryforward.py:68-128`) prove spoofing headers (`x-principal`, `authorization`, bare `sub`/`client_id`) cannot lift the principal and top-level `claims` lookalikes are not consulted. | ✅ |
| **TM-02** correlation-id validation at both boundaries | `observability.py:52` `CORRELATION_ID_RE = ^[A-Za-z0-9._-]{1,64}$`; `resolve_correlation_id` (lines 103-123) validates the inbound header, discards invalid values, logs rejection at debug **with the value redacted**; `restore_correlation` (lines 224-262) applies the same validation to both async-payload and envelope-extension sources. `handler.py:181` resolves before any response shaping, so even parse-failure 400s carry a validated id. Property tests cover accept/reject exactly per the regex. | ✅ |
| **TM-03** secret-access-key pattern | `secrets.py:65` 40-char base64 pattern, word-boundary anchored, fail-closed rationale documented; property test embeds each fixture secret at nesting depth 0-5 and always expects rejection; explicit trade-off test asserts 40-char tokens are blocked and 39-char pass (documented, not silent). | ✅ |
| **TM-04** guard before store write | `idempotency.py:191-195` `_apply_guards` runs **inside** the `@idempotent`-decorated function, before Powertools persists; `SecretLeakError` propagates through the decorator (IN_PROGRESS record deleted → key not consumed). Carry-forward test proves the DynamoDB table stays empty, the key is not consumed, and a retry re-executes. | ✅ |
| **TM-05** testing-module guards | `pyproject.toml` `[project.optional-dependencies] testing = []`; `testing.py:31-46` import-time `UserWarning` outside test contexts (`PYTEST_CURRENT_TEST` / `GALAXY_ALLOW_TESTING_IMPORT=1`); module docstring states the rule. `galaxy_common/__init__.py` does **not** import `testing` (warning fires only on explicit import). Grep: one `galaxy_common.testing` import in service code — `app.py:35` (`InMemoryPublisher`), design-sanctioned, marked `# test-only (TM-05)`, sample handler never deployed. | ✅ |
| **TM-06** constant-ARN invoke rule | `observability.py:209-213` docstring rule (compile-time constant, never request/event/DB-derived); grep confirms **no** `invoke_async` call sites in service code at all in this change. | ✅ |
| **TM-07** region in cache key | `db.py:46,103-105` cache keyed by `(host, region, user)`. | ✅ |

## Assessments required by the handoff

- **Contained-500 path (leakage?):** No. `handler.py:209-231` maps recognized downstream failures via `tmf.map_exception` (logging only the exception *type name*), and contains everything else as `TmfError(code="500", reason="InternalServerError", message="Internal service error")` with full detail (`exc_info`) logged under the correlation id only. `tmf.py:99-112` — `TmfError` has no field that can carry exception text or stack traces; the 500 body is structurally incapable of leaking internals. Parse failures (S-4) are answered generically. ✅
- **Redaction filter coverage:** `RedactionFilter` (secrets.py:91-131) masks (a) record attributes whose key matches `SENSITIVE_KEY_RE`, (b) sensitive `key=value`/`"key": "value"` shapes and bare secret-pattern tokens in `record.msg`; never raises; attached to the Powertools logger handler in `setup_observability()` (observability.py:166-167). Documented gap: message masking is skipped when `record.args` is present (placeholder-desync avoidance) — acceptable because the factory rule is to log method/path only and structured extras are masked unconditionally. Pattern-based redaction remains non-exhaustive (accepted limitation, HLD Risks). ✅
- **Outbox payload guard:** `events.py:148-151` — `assert_no_secrets` runs on the payload **before** any row is written, fail-closed (`SecretLeakError`, message never echoes the offending value); the stored row is the full envelope, so the change-4 sweeper's replay path is covered for everything guarded. Table name validated against `^[a-z_][a-z0-9_]*$` and never user input; values parameterized (T-3). See SEC-01 for the one coverage nuance. ✅
- **Secrets scan:** `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` over both source trees — no hits outside pattern definitions/redaction constants. No secret values in code, env handling or logs; the library never reads secret values (ARN-references only). ✅
- **Input handling:** no `eval`/`exec`/`pickle`/`yaml.load`/`subprocess`/`os.system` anywhere in scope; parameterized SQL only; correlation ids, principal claims and event payloads validated at their boundaries; no JSONata/templating reachable from untrusted input. ✅
- **Dependencies:** independent re-run — `uv export --no-emit-project --no-dev` + `uvx pip-audit`: **No known vulnerabilities found** (2026-12-04). No `infra/` changes in this change (no CDK/cdk-nag surface); no frontend code (no localStorage/CSP/`dangerouslySetInnerHTML` surface). ✅
- **Sample handler:** test-only, not deployed; all edges faked/moto'd; its `boom` hook and `InMemoryPublisher` import are marked and confined to the test workspace. ✅

## Findings

| ID | Severity | File:line | Issue | Fix guidance | Owner |
|---|---|---|---|---|---|
| SEC-01 | minor | `packages/py-common/src/galaxy_common/events.py:149-151` | The outbox guard covers `envelope["data"]` only. The `orderid` extension (caller-derived, e.g. `externalId`) and other envelope fields are stored and published unguarded — a secret-shaped value placed *only* in `spec.order_id` would bypass the guard. | Run `assert_no_secrets` on the full envelope (or at minimum the extensions dict) before the INSERT, keeping fail-closed semantics. | backend-developer |
| SEC-02 | minor | `packages/py-common/src/galaxy_common/idempotency.py:260-286` | The stored-response secret guard covers the body but not the stored response's `headers`; a handler that set a sensitive header (e.g. a cookie/token) would persist and replay it to duplicates. | Extend `_apply_guards` to the proxy headers, or document the handler-author rule (never put secrets in response headers) as the sole control. | backend-developer |
| SEC-03 | minor | `packages/py-common/src/galaxy_common/idempotency.py:210-212` + `185-189` | Functional, fail-closed: with `IdempotencySpec(required=False)` and no key, `execute` invokes the decorated function **without** stamping a key, but the config sets `raise_on_no_idempotency_key=True` — verified in the installed Powertools source (`persistence/base.py:174-176` raises `IdempotencyKeyError`). The command would be contained as a 500 instead of running without idempotency. No security leak (no side effect, no data exposure) and no current consumer uses `required=False` (the sample handler uses the default). | When `required=False`, build the `IdempotencyConfig` with `raise_on_no_idempotency_key=False` (Powertools then skips persistence and warns), or document that `required=False` is not yet supported. Add a regression test either way. | backend-developer |

## Threat-model mitigations verified (summary)

All TM-01…TM-07 mitigations: **yes**, landed in code (table above). Carry-forward notes: (a) principal extraction — verified by tests, re-read and genuine; (b) store-path secret guard — verified by tests, genuine; (c) testing-import / invoke_async greps — re-run independently, results match the test report.

## Handoff-relevant notes for later changes

- Change 3 (`add-identity-access`) must verify the factory's principal-claim extraction against its actual authorizer configuration and must not regress the principal prefix (binding follow-up from the threat model).
- Change 4 (`add-event-hub`) inherits the envelope shape; when it implements the EventBridge publisher and sweeper, keep the guard coverage fix (SEC-01) in place so stored envelopes are fully guarded.
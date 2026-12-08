# Security review — add-model-registry

Agent: `security-reviewer` · Mode: `code` (post-build, fast-track combined with the
full threat model in `factory/threat-model.md`) · Date: 2026-12-08

Reviewed: `services/model-registry/` (16 source modules + 190 unit tests),
`infra/lib/model-registry-stack.ts` (+ synth output), `contracts/openapi/model-registry.yaml`,
`contracts/asyncapi/model-registry.yaml`, against `factory/threat-model.md` (full STRIDE)
and AGENTS.md §2.5/§8.6. Read-only review; no code edited.

## Verdict: **PASS** (two minor findings, non-blocking)

No blocker or major finding. The R2/R3 build-verify obligations hold in the code, the
R2/R3 design risks are confirmed acceptable, and the threat-model mitigations T-1…T-12
are all verified. Two **minor** findings are listed below and posted to the board for
`backend-developer` (non-blocking per AGENTS.md §4.3b — minors proceed; threads stay
open until answered).

## Findings

### SEC-01 — minor — probe transport validates but does not PIN the resolved IP (DNS-rebinding TOCTOU)

- **File:** `services/model-registry/src/model_registry/domain.py:572-592` (`_pinned_transport`)
- **Explanation:** the SSRF guard resolves the provider hostname and validates **all**
  resolved IPs (`_resolve_and_validate`, before any socket connect — T-4 holds), but the
  production transport then opens `http.client.HTTPSConnection(host, port, ...)`, which
  **re-resolves the hostname at connect time**. The validated IP is not pinned to the
  socket, so a DNS answer that changes between the guard check and the connect (a
  classic DNS-rebinding TOCTOU) could steer the connection to an address the guard never
  validated. The design (D12) says the test "reus[es] the integration hub's pinned-client
  guard pattern", and the hub's own implementation (`services/integration-hub/src/
  integration_hub/ssrf.py:_open_pinned_socket`) closes exactly this gap: "Closing the
  DNS-rebinding TOCTOU: the OS cannot re-resolve between check and connect… the IP
  validated in step 3–4 is the one connected to." The delivered docstring claims the
  pattern but the code does not pin.
- **Exploitability (why minor, not major):** the probe is admin-gated (Cedar
  `testModelProfile`, checked before any work); https-only and port 443 only; TLS
  certificate verification is enforced (`ssl.create_default_context()`), so a rebinding
  target must present a valid cert for the provider hostname; one attempt, no customer
  data; Lambda has no EC2-style IMDS. The residual risk is connection-level probing of
  internal 443 endpoints by a malicious/compromised admin with DNS control — defense in
  depth, not an exploitable credential leak.
- **Fix guidance:** connect to a **validated IP** with SNI/Host = the original hostname
  (reuse the hub's `_open_pinned_socket` / `_PinnedHTTPSConnection` pattern, or import
  the hub's `PinnedHttpClient`), so the IP validated in the guard is the IP connected
  to; alternatively record the deviation explicitly in the design. Add a rebinding test
  (resolver returns a public IP for the guard call, a private IP for the connect call)
  asserting rejection.
- **Owner:** `backend-developer`

### SEC-02 — minor — `GALAXY_MODEL_SECRET_PREFIX` is dead config; validation uses a hard-coded default

- **File:** `services/model-registry/src/model_registry/config.py:63-71`
  (`model_secret_prefix()` — defined, never called);
  `services/model-registry/src/model_registry/domain.py:270`
  (`validate_secret_reference(value, prefix="galaxy-model-")` — default used by every
  caller); `infra/lib/model-registry-stack.ts:208` (stack sets the env var).
- **Explanation:** the stack sets `GALAXY_MODEL_SECRET_PREFIX` to the full ARN prefix
  (`arn:aws:secretsmanager:us-east-2:<acct>:secret:galaxy-model-`) and the design (§11)
  says it "scopes the secret-reference validation + test", but no handler reads it —
  `validate_profile_fields` calls `validate_secret_reference` with the hard-coded
  default `"galaxy-model-"`. Today the behaviour is identical (the ARN prefix's
  `secret:` tail equals the default), so there is no current gap; the risk is drift —
  if the platform prefix ever changes, the env var changes but validation silently
  does not, and the dead `model_secret_prefix()` misleads readers.
- **Fix guidance:** wire `config.model_secret_prefix()` into the
  `validate_secret_reference` calls (the function already handles an ARN-form prefix by
  taking its `secret:` tail), or delete the dead function + env var and document the
  hard-coded prefix.
- **Owner:** `backend-developer`

## Threat-model mitigations verified

| Threat | Verified | Evidence |
|---|---|---|
| **T-1** credential never in record/response/log/error/audit/event | ✓ | Secret-reference-only model (`domain.validate_secret_reference` rejects a raw value 400, never echoes it); resolution returns the ARN only (`domain.resolve_runtime_configuration`); `RedactionFilter` + `assert_no_secrets` fail-closed; sentinel tests (`test_domain.py` SENTINEL assertions, incl. "never in logs or response"). |
| **T-2 (R2)** probe value in-memory only, never logged/persisted/returned | ✓ | `test_profile_connectivity`: value fetched, used only as a Bearer header, `del value` in `finally`; result is fixed-reason `ModelProfileTestResult`; `test_probe_credential_never_appears_in_logs_or_response` (provider error text carrying the sentinel is not echoed); `test_probe_credential_never_appears_when_provider_fails_with_401`. |
| **T-3 (R3)** resolution/read exposes no value; admin ops Cedar-gated fail-closed | ✓ | `resolution.py` (DescribeSecret existence only); `_authorize_manage`/`_authorize_read` on every route; `galaxy_common.policy.authorize` allows only on explicit ALLOW, 403 on deny, 503 on outage, audit-write failure keeps the request denied; `test_non_admin_binding_mutation_is_403`, `test_resolution_available_to_any_authenticated_caller`, `test_resolution_inaccessible_secret_is_503`. |
| **T-4** SSRF guard before connect | ✓ (with SEC-01) | `_parse_provider_url` (https-only, no userinfo, port 443) + `_resolve_and_validate` (all IPs; private/loopback/link-local/reserved/multicast/unspecified + 2002::/16 + IPv4-mapped) run before any socket connect; `test_probe_ssrf_guard_rejects_before_connecting` (metadata IP, loopback, RFC1918, non-https, non-443, userinfo — transport never called), `test_probe_ssrf_guard_rejects_private_resolved_ip`. Gap: connect re-resolves (SEC-01). |
| **T-5** mass assignment / immutability | ✓ | `IMMUTABLE_PROFILE_PATCH_FIELDS` (name/state), `IMMUTABLE_BINDING_PATCH_FIELDS` (agent), `validate_patch_fields` + pydantic `extra="forbid"` + contract `additionalProperties: false` on all four command schemas; `test_rebind_cannot_change_agent`. |
| **T-6** no secret in event/audit payload | ✓ | `assert_no_secrets` guards the full outbox envelope before the row (`galaxy_common.events.OutboxWriter.write`) and audit `changed_fields` before the row (`repository.insert_audit`); `test_credential_shaped_envelope_is_rejected_fail_closed` (poisoned row → SecretLeakError, no row stored); secretReference audit records reference identifiers only. |
| **T-7** authz fail-closed, no side effect on deny | ✓ | `authorize()` runs before any DB read/provider call on every gated route (incl. `test_model_profile` — non-admin gets 403, no provider call); VP timeout ~3 s, no retry; `GALAXY_POLICY_FORCE_FAIL` never set by the stack. |
| **T-8** fallback cycle-safe | ✓ | `validate_fallback_acyclicity` (visited set, self-reference 400, cycle report, terminates); resolution carries the fallback name without walking. |
| **T-9** IAM least privilege | ✓ | `cdk synth` output (`infra/cdk.out/Galaxy-dev-ModelRegistry.template.json`): API role = `dsql:DbConnect`+`DbConnectAdmin` on the cluster ARN, `verifiedpermissions:IsAuthorized` on the store's actual ARN, `secretsmanager:DescribeSecret`+`GetSecretValue` scoped to `secret:galaxy-model-*` and `secret:galaxy/dev/model-registry/m2m-client-secret*` only; migration role = `dsql:DbConnectAdmin` only; **no** `events:PutEvents`, no S3/SQS/DynamoDB/cognito-idp. cdk-nag `AwsSolutionsChecks` registered as a policy-validation plugin (errors fail synth); documented acknowledgments APIG4/L1/IAM4/IAM5. |
| **T-11** correlation propagation | ✓ | `X-Correlation-Id` request+response on every route (handler factory, defensive substitution never raw echo); `correlationid` on events; `correlation_id` on audit rows. |
| **T-12** idempotency / replay | ✓ | `require_idempotency_key` on every state-changing command (400 `MissingIdempotencyKey`); natural-key unique constraints; `UniqueViolation` → 409, not retried; audit+outbox roll back with the aborted transaction; `test_duplicate_agent_is_409`, `test_binding_requires_idempotency_key`. |
| **T-13** parameterized SQL | ✓ | All repository statements use `%s` placeholders; SET/WHERE fragments from static column maps; `fields=` is a post-query projection. |
| **T-17/T-18** error/log hygiene; M2M secret | ✓ | TMF error model carries no exception text; handler logs method+path only; `m2m.py` reads the secret at run time, never logs/caches/returns it, error path names only the exception type (never echoes the request that carries the secret); only the token is cached (55 min, in memory). |
| **T-10** no hard-coded provider/model id | ✓ (in scope) | No seed custom resource in the stack; service code is fully config-driven; agent-side check is a forward note for changes 8/12. |

## Other checks

- **Input handling:** closed pydantic payloads at every boundary; paging validated
  (limit 1–1000, no silent clamping); enum filters validated; UUID path ids → 404 on
  malformed; no `eval`/`exec`; only deserialization is `json.loads` of the Cognito token
  response (safe).
- **Secrets hygiene:** `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` over
  `services/model-registry` is clean — every match is a `max_tokens` field name, a test
  fixture or a poison test; no secret value in code, env files or the repo.
- **Dependencies:** `uvx pip-audit` (exported workspace requirements): **no known
  vulnerabilities**; `npm audit --omit=dev`: **0 vulnerabilities**.
- **Tests:** 190/190 pass (`uv run pytest services/model-registry/tests`).
- **Frontend:** N/A (no UI in this change).
- **Agents/MCP:** N/A in this change; forward notes recorded in the threat model
  (change 12 confirmation turns + Verified Permissions for side-effecting tools).

## Board

Two finding threads posted to `backend-developer` (SEC-01, SEC-02 — both minor,
non-blocking). No open thread was addressed to `security-reviewer` at review start.

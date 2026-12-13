# Security code review: add-intake-routing-and-agreement

Mode: `code` (after tests pass). Inputs: `factory/threat-model.md` (pre-build,
PASS — §6 build-verification points carried here), `factory/test-report.md`
(test stage PASS, minor-only), the delivered diff `cded622f..HEAD`, AGENTS.md
§8.6. Every claim below is verified against the **code** (file:line), not just
the test suite; the security tests named in the handoff were confirmed present
and map onto these code paths.

## Verdict: **PASS** (no blockers, no majors)

No new security defects found. All seven threat-model build-verification
points (§6) and the two D13 build conditions (threat-model-1/-2) hold in the
delivered code. Two minor observations are recorded at the end (neither needs a
fix cycle; neither is a defect against the threat model).

---

## 1. Build-verification points — verified

### Point 1 — T-3/T-4: substitution + id-only agreement read ✅

- **Id-only read, href never fetched:** `services/product-ordering/src/product_ordering/agreement.py:300-308` —
  the hub `/invoke` body carries `payload: {"agreementId": agreement_id}` only.
  The client's sole outbound call is `POST {GALAXY_HUB_URL}/invoke`
  (`agreement.py:310-316`); `GALAXY_HUB_URL` is fixed stack config
  (`config.py:55-58`, `infra/lib/product-ordering-stack.ts` env block on both
  functions). No code path in product-ordering fetches `agreementReference.href`
  — it is stored (`repository.py` typed columns) and echoed on read
  (`orders.py:341-348`) only. Confirmed by
  `tests/security/test_product_ordering_security.py:643`
  (`test_g_agreement_read_resolves_by_id_only_href_never_fetched`).
- **URL-encoding before substitution:** `services/integration-hub/src/integration_hub/invoke.py:442`
  and `:451` — `quote(value, safe="")` (unreserved chars only; `/ ? # : @ [ ] %`
  and control chars percent-encoded, so a value can never break out of its path
  segment or introduce a host/query/fragment). Booleans, `null`, missing, empty
  and non-scalar values fail closed with `missing-path-param` and **no request
  sent** (`invoke.py:435-449`). A placeholder with no `pathParams` entry also
  fails closed (`invoke.py:428-434`).
- **Guard runs on the fully-substituted URL:** substitution is step 4b
  (`invoke.py:200-219`); the SSRF guard is step 6 (`invoke.py:240-252`) and
  validates `base_url.rstrip("/") + substituted_path` with
  `registered_host=ssrf.parse_url(base_url).host` — the delivered guard
  (`ssrf.py`, untouched by this change) pins the registered host, is https-only,
  port 443, no userinfo, blocks private/loopback/link-local (incl.
  `169.254.169.254` and the `::ffff:`/`64:ff9b::` forms), resolve-validate-pin,
  redirects never followed. Save-time `pathParams` validation
  (`registry.py:_check_path_params`, placeholder↔entry bijection, non-empty
  payload field names, queue-transport rejection) prevents malformed shapes.
- **Id-binding of the response:** `agreement.py:374-376` — an agreement whose
  `id` differs from the requested id is rejected 503 (a swapped/redirected read
  is unusable data).

### Point 2 — T-5: routing predicate library is pure ✅

`services/product-ordering/src/product_ordering/routing.py` — imports are
stdlib-only (`routing.py:40-45`: `collections.abc`, `dataclasses`, `datetime`,
`typing`); no `eval`/`exec`/`compile`, no expression engine, no JSONata, no
I/O, no clock/randomness in the evaluation path (`evaluate`/`_predicate_matches`,
`routing.py:233-299`). Conditions are `{field, op, value}` data with a fixed
vocabulary; unknown field / op / type-mismatch rejected at save time by
`validate_condition` (`routing.py:376-451`), invoked from the rule APIs
(`intake_rules.py:239-247`, `_validate_target_path` `:250-254`). Evaluation is
defensive too: a stored rule outside the `target_path` enum never fires
(`routing.py:295-296`); an incomparable value makes the predicate not-match
(`routing.py:220-230`). Confirmed by
`services/product-ordering/tests/test_routing.py:235`
(`test_module_has_no_eval_exec_or_expression_engine`) and the save-time
vocabulary tests.

### Point 3 — T-6/T-7: closed payloads ✅

- **Rule create/patch:** `intake_rules.py` — `IntakeRoutingRuleCreate`
  (`:158-171`), `IntakeRoutingRulePatch` (`:174-186`),
  `ContractedValueValidationRuleCreate` (`:199-212`),
  `ContractedValueValidationRulePatch` (`:215-227`): all
  `ConfigDict(extra="forbid")` against the contract allowlists;
  `id`/`href`/`seeded`/`conditionVersion`/`createdBy|At`/`updatedBy|At` are
  server-assigned and rejected naming the key. `null` in a merge-patch rejected
  (`_reject_nulls`, `:412-416`); patch columns written only through the fixed
  identifier dicts in `repository.py` (`_ROUTING_RULE_PATCHABLE` /
  `_CONTRACTED_VALUE_RULE_PATCHABLE` — values always `%s` parameters).
- **ProductOrder create:** `accept.py:159-184` — `ProductOrderCreate` is
  `extra="forbid"`; `intakePath` and `contractedValueValidation` are absent
  from the allowlist (rejected on create, server-assigned at acceptance,
  `accept.py:371-373`, `:587-589`).
- **TMF622 PATCH:** `orders.py:124-135` — `PATCHABLE_FIELDS` is **unchanged**
  (`{description, category, priority, requestedStartDate, requestedCompletionDate,
  place, relatedParty, billingAccount}`); `agreementReference`, `intakePath`,
  `contractedValueValidation` are not patchable. (The `orders.py:110-113`
  additions are the read-side `fields=` selection allowlist only — post-query
  projection, never reaches SQL.)
- **Invoke seam:** `invoke.py:77-88` — `InvokeRequestModel` is
  `extra="forbid"`.

### Point 4 — T-8: secrets ✅

- `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` over
  `services/product-ordering/src`, `services/integration-hub/src`,
  `simulators/cpq/src`: **no hardcoded values** — only code references (ARN
  constants, secret-name env overrides, empty-token guards, the delivered
  hub-managed-namespace regex `registry.py:240-262`). The agreement API key
  exists only as Secrets Manager ARNs: `galaxy/dev/cpq-simulator/api-key`
  (CPQ stack `ApiKeySecret`, generated 64-char placeholder) and the mirrored
  `galaxy/dev/integration-hub/registry/agreement-system/api-key`
  (`scripts/register-agreement-simulator.py:154-195`, value passed
  `get_secret_value` → `create_secret` without ever printing).
- **Never logged:** the simulator reads the key at run time, caches per warm
  env, never logs it (`simulators/cpq/src/cpq_simulator/router.py:161-212`);
  the M2M token provider logs only "obtained M2M access token"
  (`product_ordering/m2m.py:100`); the agreement client never logs the payload
  or the hub response body; the hub never logs the target's response body
  (point below). No durable executions exist in this change (synchronous read),
  so no durable step results carry secrets.
- **Not returned by any API:** the key is verified server-side only
  (`_require_api_key`, constant-time `hmac.compare_digest`,
  `router.py:193-212`); no handler echoes it.
- Test gate: `tests/security/test_secret_inspection.py:124`
  (`test_no_hardcoded_secrets_in_source`) covers the three packages.

### Point 5 — D15: independent auth routing on the simulator API ✅

`simulators/cpq/src/cpq_simulator/router.py` — the two surfaces are separate
route families dispatched by base-path prefix (`handler`, `:1798-1805`):
`/tmf-api/agreementManagement/v5` → `_AGREEMENT_ROUTES` (read-only GETs),
`/_sim/cpq` → `_ROUTES` (control). The base paths are disjoint constants
(`config.py:32`, `:43`). The agreement handlers are
`tmf_handler(exempt=True)` with the `X-Api-Key` check enforced **inside the
core** (`_list_agreement`/`_get_agreement` call `_require_api_key` first,
`:753-756`, `:782-785`; constant-time compare, 401 on missing/invalid); the
control handlers carry `auth=_AUTH` (admin JWT) **and** `_require_admin()`
inside (`_seed_agreement` `:848-853`, `_set_agreement_state` `:878-883`).
Neither path can reach the other's table, so there is no auth fall-through in
either direction. Deployed as a second route on the same API + Lambda
(`infra/lib/cpq-simulator-stack.ts`, `${AGREEMENT_API_BASE}/{proxy+}`).
Confirmed by `tests/security/test_cpq_simulator_security.py:610`
(`test_f_control_api_rejects_api_key_without_jwt`) and the dedicated
independent-routing test.

### Point 6 — T-15: agreement-response validation is fail-closed ✅

`agreement.py:362-377` — Pydantic v2 `Agreement.model_validate` at the
boundary; a `ValidationError` raises 503 **without echoing the validation
detail** (it could quote the payload); a non-dict `data` is 503; an id mismatch
is 503. Required fields (`id`, `status`, `engagedParty`, `agreementPeriod`,
`agreementItem`) are mandatory on the model (`agreement.py:133-137`).
Contracted-value comparison is deterministic code (`validation.py`) with no
eval/templating: an incomparable/type-mismatched pair returns `False` from
`_holds` (`validation.py:111-135`) → a **violation** (reject), never a silent
pass; a stored rule outside the comparison enum fails closed
(`validation.py:252-264`); a missing ordered/contracted value is a violation.
Only `pass` outcomes are ever recorded (`validation.py:443-447`).

### Point 7 — IAM least privilege ✅

- `infra/lib/cpq-simulator-stack.ts` — the API function role's new
  `secretsmanager:GetSecretValue` is scoped to `apiKeySecret.secretArn` (the
  exact deploy-time ARN token; no wildcard). Verified in a **fresh**
  `npx cdk synth` (the checked-in `cdk.out` predated the change): the
  synthesized `Galaxy-dev-CpqSimulator` template grants
  `secretsmanager:GetSecretValue` on `{"Ref": "ApiKeySecretF1B08E61"}` — that
  secret only. The pre-existing `m2m-client-secret*` grant is unchanged.
- **No new execution roles:** the two new CR functions
  (`ContentSeedFunction`, `HubCallerSeedFunction`) reuse the standard per-stack
  grants; each carries DSQL connect only (`product-ordering-stack.ts` —
  no Secrets Manager, no DynamoDB, no VP, no queues).
- **cdk-nag clean:** `npx cdk synth` succeeds with `AwsSolutionsChecks`
  registered as a validation plugin (`bin/galaxy.ts:56`); the new SMG4
  acknowledgment is explicit with a reason (`cpq-simulator-stack.ts`).
- **Cedar:** `manageIntakeRules` is `principalTypes: ['User']` only
  (`identity-stack.ts:806-821`) — a machine client can never be admitted
  (T-1); the `catalogManager` permit is role-keyed
  (`product-ordering-stack.ts`, `CatalogManagerManageIntakeRules`); a
  customer PM gets no permit → implicit deny → 403, fail closed
  (`intake_rules.py:372-380`, VP error → 503).

## 2. D13 build conditions — verified

- **threat-model-1 (the 400 never echoes the target's body):**
  `agreement.py:220-238` — `_unavailable`/`_verification_failed` construct
  generic messages naming the fault class / the agreement only;
  `_map_result` (`:333-360`) maps by error **code** (`target-4xx` → 400 naming
  the agreement + rejection fact; every other non-retryable code → 503) and
  never interpolates the hub's `error.message`; a transport exception's detail
  is dropped (`:317-321`, only the exception type name); Pydantic detail is
  dropped (`:367-373`). Confirmed by
  `tests/security/test_product_ordering_security.py:685`.
- **threat-model-2 (target status logged distinctly, body never logged):**
  `transports.py:253-262` — the failed outcome carries `http_status` (the body
  is never carried); `invoke.py:456-471` — `_log_target_failure` logs
  `targetHttpStatus` + `errorCode` + system/operation on a warning, so a
  credential-misconfig 401/403 (classified `target-4xx`) is alertable. No
  target body reaches any log.

## 3. General checklist (AGENTS.md §8.6 + review mode)

| Check | Result |
|---|---|
| AuthN on every new/changed route | ✅ Rule handlers are `tmf_handler(auth=auth_config())` with commands additionally Cedar-gated; the simulator's agreement surface authenticates via `X-Api-Key` in-core (documented `exempt=True` deviation, point 5); the hub seam is unchanged (M2M bearer + `hub_caller` gate, `router.py:423-445`); the async queue keeps the IAM-only posture (AR-1). |
| Input validation at every boundary | ✅ Pydantic closed models on rule create/patch, order create, invoke request; hub registry save-time `pathParams` validation; simulator agreement-seed payload validation (`router.py:814-845`); `agreementReads` config closed + enum + bounded latency (`router.py:490-522`). |
| Parameterized SQL only | ✅ New repository functions use `%s` placeholders throughout; filter/ORDER/SET clauses are built from fixed module constants (`repository.py` `_ROUTING_RULE_*`, `_CONTRACTED_VALUE_RULE_*`); `fields=` selection is post-query projection (`intake_rules.py:355-363`). |
| No `eval`/`exec`/dangerous deserialization | ✅ Grep over the changed sources: none. JSONata remains registry-config-only (admin-managed mappings, delivered sandbox); the agreement operation carries **no** mappings (`register-agreement-simulator.py:280-289`), so untrusted payload never reaches a JSONata evaluation — it only reaches the quoted path substitution. `json.loads` on trusted hub responses only. |
| Secrets | ✅ Point 4 above. |
| Dependencies | ✅ `npm audit --omit=dev`: **0 vulnerabilities**. `uvx pip-audit` (uv workspace): **no known vulnerabilities**. (The historical 22 npm findings were dev-time chains; `--omit=dev` is clean.) |
| Frontend | N/A — no `apps/**` or `packages/ui-kit` changes in this diff. |
| Agents / MCP tools | N/A — no `agents/**` changes. The order-intake agent consumes the rejection reasons through the existing TMF-shaped `Error` (no new untrusted-input path; threat-model T-19 seam recorded). |
| Idempotency / DLQ replay safety | ✅ Sync: principal-scoped gateway keys; routing rejections replay only to the same principal (T-10); agreement 503s raise → key not consumed → retry re-evaluates → `UNIQUE(external_id)` yields exactly one order. Async: `accept_async` skips the gateway; the `UNIQUE(external_id)` guard is the dedupe; routing rejection logged + acked as permanent (`consumer.py:180-196`); a 503 raises → redelivery → DLQ after 5; redrive re-runs under the UNIQUE guard. The hub invoke is idempotency-wrapped with the D5 `failed`-does-not-consume rule (`invoke.py:104-143`). |
| Region / stack hygiene | ✅ Fresh synth: all stacks in `us-east-2`; the new ProductOrdering → IntegrationHub edge is one-way (`bin/galaxy.ts`, `addStackDependency`) — no CFN cycle. |

## 4. Findings

**None.** No blocker, no major, no actionable minor defect against the threat
model.

### Observations (not findings — no fix cycle required)

1. **`scripts/register-agreement-simulator.py:133`** — the sign-in failure path
   prints the whole Cognito `initiate_auth` response
   (`SystemExit(f"...: {resp}")`). This fires only when the response carries no
   `AccessToken` (in which case `AuthenticationResult` is normally empty), the
   output goes to the operator's own terminal, and it is a dev-time deploy
   script — negligible. If ever touched, narrowing the message to the status
   code would be tidy. Owner noted for the record: `devops-engineer`.
2. **`assert` in production paths** — `accept.py:258` and
   `simulators/cpq/.../router.py` (`_set_agreement_state`) use `assert` for
   logically-unreachable states. Lambda Python does not run under `-O`, so the
   asserts are live; a failure would be a 500, not a security hole. Style only.

### Cross-references (already tracked, not security)

- **TEST-AIR-1** (m-1365) and **TEST-AIR-2** (m-1366), test-report defects:
  contract-shape strictness issues (null optional fields in the agreement
  response; explicit `"@type": null` accepted). Both minor, pinned, owner
  `backend-developer` (TEST-AIR-2 partly `technical-designer`). Reviewed for
  security impact: neither enables injection, leakage, auth bypass or mass
  assignment. No change to this verdict.
- The pre-existing `tests/security` cross-module caller-injection failures
  (PRE-1, documented precedent `add-nrm-simulator-and-billing-bridge §6.3`)
  are test-harness hygiene, not product defects; the three changed packages'
  security modules are green within the same run.

## 5. Threat-model mitigations verified (summary table)

| TM item | Verified in code | Where |
|---|---|---|
| T-1 rule-command authZ (Cedar, Users only, fail-closed) | ✅ | `intake_rules.py:372-380`; `identity-stack.ts` schema; `product-ordering-stack.ts` policy |
| T-2 agreement-path bypass (routing first, reference trigger) | ✅ | `accept.py:235-274`, `:362-373` (lld-1 correction: the reference triggers the read; the rule rejects reference-less mis-routes) |
| T-3 SSRF via substitution | ✅ | `invoke.py:200-252`, `:405-453`; `registry.py:_check_path_params` |
| T-4 SSRF via href | ✅ | `agreement.py:300-316` (id-only; href never fetched) |
| T-5 predicate injection | ✅ | `routing.py` (pure, vocabulary) |
| T-6 rule mass assignment | ✅ | `intake_rules.py` closed models; `repository.py` fixed patch dicts |
| T-7 TMF622 PATCH mass assignment | ✅ | `orders.py:124-135` (unchanged allowlist) |
| T-8 secret leakage | ✅ | Point 4; `register-agreement-simulator.py` (never prints values) |
| T-9 / threat-model-1 error leakage | ✅ | `agreement.py:220-238`, `:333-360` |
| threat-model-2 distinct target-status log | ✅ | `invoke.py:456-471`; `transports.py:253-262` |
| T-10 cross-principal idempotency replay | ✅ | delivered principal-scoped gateway; `accept.py:658-663` |
| T-11 outage DoS (clean 503) | ✅ | `agreement.py:317-360`; registry timeouts `register-agreement-simulator.py:268` |
| T-15 malformed/hostile response | ✅ | `agreement.py:362-377`; `validation.py:111-135`, `:252-264` |
| T-16/D15 simulator surface auth | ✅ | Point 5 |
| T-17 repudiation | ✅ | `createdBy`/`updatedBy` stamped (`intake_rules.py:366-369`; seed `SEED_AUTHOR`) |
| T-18 callback spoofing | N/A | no callback (synchronous read; `hub_caller` row seeded with NULL callback targets, `integration-hub-seed` sync-read validation) |
| T-19 prompt injection / agent overreach | N/A | no agents/MCP/UI in this change; deterministic validation code only |

---

Handoff: see the factory handoff block in the reviewer's final message
(`stage: review-security`, verdict PASS).
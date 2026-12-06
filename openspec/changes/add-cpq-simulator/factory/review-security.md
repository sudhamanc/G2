# Security review: add-cpq-simulator

Mode: `code` (post-test). Reviewer: security-reviewer. Inputs: the changed
files (handoff list + `git log change/add-cpq-simulator`), the threat model
(`factory/threat-model.md`, T-1..T-17, TM-CPQ-01..06), AGENTS.md §8.6, and the
test report (`factory/test-report.md`). Board: all four threat-model finding
threads (m-0172 / m-0173 / m-0174 / m-0179) verified in code and resolved
(m-0213..m-0216); one new minor finding posted (m-0217).

## Verdict

**PASS.** Every §8.6 requirement for this change is implemented and verified in
code; every threat-model mitigation is present (table below). One **minor**
finding (SEC-CPQ-01, hygiene) — no blocker, no major.

Verification runs (this review, commit a79e085):

| Check | Result |
|---|---|
| `uv run pytest -q` (simulators/cpq) | 201 passed |
| `uv run pytest -q` (tests/stubs/order-intake) | 25 passed |
| Security suite `tests/security/test_cpq_simulator_security.py` (per test-report 7.4) | 36 passed — (a) SSRF ranges, (b) redirects never followed (real local server), (c) sentinel token/secret never leak, (d) mass-assignment rejections, (e) hostile identity values |
| `npx cdk synth` (infra/) | exit 0 — cdk-nag clean (all suppressions carry written reasons) |
| `npx openspec validate add-cpq-simulator --strict` | valid |
| `git grep` secrets pattern (simulators/cpq, tests/stubs, both stacks) | clean — only test sentinels and identifier names |
| `git grep` eval/exec/pickle/yaml.load/subprocess/localStorage (production code) | none |
| Dependency audits (test-report 7.6) | pip-audit: 0 vulns (51 packages); npm audit: 22 **pre-existing** (dev-tooling/infra-build chains, none introduced by this change — tracked as m-0201) |

## Threat-model mitigations verified

| # | Mitigation | Verified in code | Where |
|---|---|---|---|
| T-1/T-2 | Authn on every route; M2M token rejected on the control API | Yes — every per-route handler is `tmf_handler(auth=_AUTH)` (required-by-default factory); audience = the PKCE web client only; M2M principals get `roles=()` | `router.py:1176-1241`, `config.py:35-43`, `cpq-simulator-stack.ts:130-132`; tests `test_router_auth.py` (wrong-audience, no-state-change) |
| T-3 | Admin gate, fail closed | Yes — `_require_admin()` checks `"admin" in caller.roles` from the **verified** `cognito:groups` claim; missing claim → `roles=()` → 403; recorded deviation TM-CPQ-04 stands | `router.py:119-134`; tests `test_router_auth.py::test_caller_without_the_admin_role_is_forbidden` |
| T-4 | SSRF guard on `targetUrl` | Yes — https-only; blocked ranges on IP literals **and every resolved address**; fail closed on resolution failure/empty/malformed answer (TM-CPQ-01 closed); re-checked on every config write **and every submission**; redirects never followed (`_NoRedirect`) | `url_guard.py:71-141`, `target_client.py:73-85,163-165`, `router.py:448-459`; tests `test_url_guard.py` (10 cases), security suite (a)+(b) |
| T-5 | Async channel target | Yes — consumed by the AWS SDK only; `sqs:SendMessage` granted by the stub stack on the stub queue only (cross-stack, no wildcard); fail-fast target patterns enforced (TM-CPQ-02 closed) | `target_client.py:200-261`, `domain.py:62-67,581-638`, `order-intake-stub-stack.ts:197-207` |
| T-6 | M2M secret/token never leak | Yes — secret read from Secrets Manager at call time; error paths name only the exception type (never the request); token in-memory 55-min cache only; records carry only the synthetic request + target's TMF-shaped reply; seed CFN handler re-raises generically | `m2m.py:59-89`, `target_client.py:57-62,189-192`, `router.py:983-1004`, `seed.py:297-302`; security suite (c) sentinel tests |
| T-7 | Mass assignment closed | Yes — `additionalProperties: false` on all four closed schemas (ChannelConfig fixed, m-0179 resolved); handler `_reject_unknown_keys` rejects unknown keys naming the key; atomic `UpdateExpression` over `CONFIG_MUTABLE_FIELDS` only — `submissionCounter` never writable | `cpq.yaml:1299,1383,1412,1542`, `router.py:82-103,152-160`, `store.py:36-46,199-228`; security suite (d) |
| T-8 | Template injection | Yes — structural substitution on the parsed object tree; identity values boundary-bound to `^[A-Za-z0-9._-]{1,64}$` at the router **and** re-checked in the builders (TM-CPQ-03 closed) | `domain.py:58,74-87,508-554`, `router.py:572-576`; tests `test_domain.py`, `test_submissions.py`, security suite (e) |
| T-9 | Bounded injection + throttle | Yes — 270 s budget guard on the merged config; stage throttle 100/50 on both APIs; `limit` ≤ 1000, `offset` ≥ 0; 64 KiB body cap; record written before first attempt | `domain.py:463-491`, `router.py:79,163-188,1326-1334`, both stacks' throttle |
| T-10 | Stub receiver authenticated | Yes — M2M Bearer, RS256/JWKS, audience pinned to the simulator's client id; unauthenticated → 401; test-scoped, retired when change 4 lands | `order-intake-stub-stack.ts:111-117`, `stub_order_intake/deps.py:48-66`, `router.py:66-76` |
| T-11 | Idempotency | Yes — `POST /submissions` requires the control `Idempotency-Key` (principal-scoped gateway, delivered); target-facing `externalId` + `Idempotency-Key` stable across retries and reused under `repeat-last`; stub dedupes on both keys and replays the original result | `router.py:1197-1202`, `domain.py:311-354`, `stub_order_intake/handler.py:47-122` |
| T-16 | IAM least privilege | Yes — per-function grants: DynamoDB on own tables only, `GetSecretValue` scoped to the cpq-simulator secret path, queue-scoped SQS grant, the one documented `events:PutEvents` wildcard (TM-CPQ-06 accepted, suppression reason written); seed role wildcard-free; cdk-nag clean | `cpq-simulator-stack.ts:142-173,206-220`, `order-intake-stub-stack.ts:119-124,177-183` |
| T-17 | Destructive controls admin-only | Yes — `POST /reset` and `POST /seed` both behind `_require_admin()`; seed is get-or-create (cannot wipe operator config); reset is the designed behavior | `router.py:1142-1169`, `seed.py:235-277` |

Galaxy-specific checks (§8.6): SSRF guard — yes (above); callback spoofing —
N/A (pure client, receives no callbacks); IDOR — N/A (admin-only, no
customer-scoping dimension); prompt injection / agent overreach — N/A (no
agents/MCP in this change; forward obligation recorded T-13); secrets in logs /
records / events — none (no events, no durable steps; sentinel tests pin the
two leak paths); mass assignment — closed (above); DLQ replay safety — N/A
(no DLQ in this change; the stub's queue+DLQ recorder runs the same idempotent
handler, `recorder.py`); frontend — N/A (no UI); `eval`/`exec`/unsafe
deserialization — none (JSON only, via `json.loads`).

## Findings

| Id | Severity | File:line | Finding | Fix guidance | Owner | Board |
|---|---|---|---|---|---|---|
| SEC-CPQ-01 | minor | `simulators/cpq/src/cpq_simulator/router.py:706,721` | The outbound `X-Correlation-Id` (target call, SQS attributes, EventBridge Detail) carries the **raw** inbound header (`request.headers.get("x-correlation-id", "")`), not the correlation id the `tmf_handler` factory validated/generated for this request (`resolve_correlation_id` → request scope via `use_correlation`). The raw value is gateway-constrained (no control characters) and the surface is admin-only, so impact is negligible — hygiene/consistency only. The stub router has the same pattern but is harmless there (`_shape` overwrites the response header). | Use the validated id from the request scope: `get_correlation()` from `galaxy_common.observability` (`ctx.correlation_id if ctx else ""`). One line per site. | backend-developer | m-0217 (non-blocking) |

No blocker or major findings.

## Notes

- The four threat-model build-stage requirements (TM-CPQ-01 redirects/fail-closed,
  TM-CPQ-02 target patterns, TM-CPQ-03 structural substitution) and the
  ChannelConfig contract closure (m-0179) are all implemented and were verified
  in-thread (m-0213..m-0216) before this verdict.
- Accepted risks from the threat model stand unchanged (TM-CPQ-04 handler-side
  admin gate instead of VP; TM-CPQ-05 30 s gateway ceiling; TM-CPQ-06
  `event-bus/*` wildcard; no host allow-list; 60-min revocation window;
  teardown runbook for the M2M client).
- Pre-existing repo-level items outside this change's scope, already tracked on
  the board: npm audit 22 pre-existing vulns (m-0201), cross-module test
  interference (m-0200), root pytest recursion into `infra/cdk.out` (m-0066).
# Security review: add-identity-access

Mode: `code` (post-test). Inputs: `factory/threat-model.md` (TM-01…TM-08),
`design.md`, `specs/identity-access/spec.md`,
`contracts/openapi/identity-access.yaml`, and the implementation on branch
`change/add-identity-access` (HEAD `b9b632a`):
`services/identity-access/**`,
`packages/py-common/src/galaxy_common/{auth,policy,handler,idempotency,secrets,db}.py`,
`infra/lib/{identity-stack,foundation-stack}.ts`,
`infra/lib/constructs/{galaxy-http-api,galaxy-python-function}.ts`,
`infra/lambda/{m2m-provisioner,seed}/**`, `scripts/demo-identity-access.py`.

Known and accepted, not re-reported (carried-forward follow-ups): SR-01
(Lambda role scoping), SR-02 (pin uv in Docker fallback), SR-03 (L1
suppression aging), RC-01 (smoke-test env validation), TM-01 residual
(version-string exposure / principal-claim binding).

## 1. Verdict

**CHANGES_REQUESTED.** All eight threat-model mitigations are implemented as
designed and verified below, but the review found one **major** defect the
tests cannot catch: the identity Lambda's IAM role is missing
`cognito-idp:DeleteGroup`, which `patch_role` calls during a role rename —
the rename fails **after** its side effects are applied, leaving the old
Cognito group alive with all its members (a stale privilege grant). Two
minors accompany it (rename atomicity guidance, missing teardown-runbook
cleanup steps promised by the design).

## 2. Threat-model mitigations verified

| Id | Mitigation | Verified | Evidence |
|---|---|---|---|
| TM-01 | RS256 pinning, `token_use == "access"`, deterministic principal-kind rule, principal-scoped idempotency | **Yes** | `packages/py-common/src/galaxy_common/auth.py`: `_ALGORITHMS = ["RS256"]` passed explicitly to `jwt.decode` (L70, L275); `token_use != "access"` → 401 `InvalidTokenType` (L291–292); `kind = "client"` iff `sub == client_id`, never keyed on absence of `cognito:groups` (L299–319); `require: ["exp", "iat"]` (L277). `idempotency.py`: effective key `{handler}#{principal}#{sha256(resolved_key)}` with the principal read from the **verified** caller contextvar first, never a caller-writable header (L127–172, L262–263). |
| TM-02 | Auth required-by-default in `tmf_handler` | **Yes** | `handler.py` L186–196: raises `ValueError` **at construction** when neither `auth=AuthConfig(...)` nor `exempt=True` is supplied (and rejects both together). All 7 per-resource handlers pass `auth=auth_config()` (`roles.py:262`, `user_roles.py:238`, `users.py:193`, `assignments.py:226`, `audit_entries.py:179`, `demo.py:238,244`); `exempt=True` is used nowhere. Authentication runs after parse and **before** the idempotency gateway (L251–259). Router 404 for unknown routes is the recorded decision (no protected data addressed). |
| TM-03 | Revocation window bounded by token lifetime; recorded | **Yes** | `identity-stack.ts` L96–98: access/ID 60 min, refresh 30 d; window recorded in design (security flags). |
| TM-04 | TMF merge-patch mutable-field allowlist | **Yes** | `roles.py` L66–78: fixed SQL literals per allowed key combination (never built from the request); only `name` (non-system) and `description` are applied (L190–198); `id`/`href`/`@type`/`isSystem`/`createdAt`/`updatedAt` are never read from the body. |
| TM-05 | Audit in same transaction; audit-write failure stays denied | **Yes** | `audit.py`: `write_audit_entry(conn, …)` inserts inside the caller's open `db.transaction()` — every command handler calls it in the same `work(conn)` as its change (`roles.py:161,213`, `user_roles.py:174,211`, `users.py:171`, `assignments.py:175,202`). `policy.py` L316–332: a deny/503 audit-write failure raises `RuntimeError` (→ contained TMF 500); the request is never allowed. |
| TM-06 | Custom-resource secret hygiene; no-rotation acceptance; teardown runbook | **Partial** | Hygiene: **Yes** — `m2m-provisioner/handler.py` + `seed/handler.py` attach `RedactionFilter` to the root logger, re-raise with generic messages (exception *type* only), run `assert_no_secrets` on the CFN `Data`, and return **only** the client id / a status summary; `provision.py` reads `ClientSecret` into local scope only and never logs it; `seed.py` generates passwords with `secrets.SystemRandom` and writes them straight to Secrets Manager. No-rotation acceptance: recorded (`identity-stack.ts` L56–61, design). **Runbook cleanup steps: missing** — see finding SR-06. |
| TM-07 | MFA-off / no Advanced Security Mode acceptance recorded | **Yes** | `identity-stack.ts` L56–61 (comment) + `AwsSolutions-COG2`/`COG8` acknowledgements with written reasons (L397–410). |
| TM-08 | JWKS refetch bound | **Yes** | `auth.py` L65–66, L140–197: `PyJWKClient(cooldown_duration=60)` plus a resolver-level bound — at most one refetch per `jwks_url` per 60 s; inside the window an unknown `kid` propagates the error without another outbound fetch. |

Galaxy-specific checks:

- **SSRF:** none — the only outbound URL on the auth path is the JWKS endpoint,
  derived from the fixed `GALAXY_AUTH_ISSUER` env (`config.py` L18–26), never
  from request input. The demo script's API URL is guarded to
  `https://*.execute-api.us-east-2.amazonaws.com` (`demo-identity-access.py`
  L141–156). Pass.
- **Callback spoofing / prompt injection / DLQ replay:** N/A for this change
  (no callbacks, no agents, no events) — matches the threat model. Pass.
- **IDOR:** two-layer control implemented as designed — collection queries are
  row-filtered in the handler on the typed `customer_key` column **before**
  serialization, a PM filtering by an unassigned customer gets 403
  (`demo.py` L159–189), and item reads are decided per item with the item's
  `customer_key` as `targetCustomer` (L192–212). The row filter fails closed
  when no caller is present (L100–107). Cedar is default-deny; the helper is
  the only decision path. Pass.
- **Mass assignment:** covered by TM-04 above. Pass.
- **Secrets in logs/events/step results:** no durable steps or events in this
  change; no secrets in Lambda env vars (`identity-stack.ts` L291–303 carries
  only non-secret config); no JWTs, secrets or `cdk-outputs` committed
  (`git grep` clean — only test fixtures with fake tokens); py-common
  redaction + `assert_no_secrets` on the idempotency store cover response
  bodies and headers (`idempotency.py` L319–351). Pass (pattern-based
  redaction non-exhaustive — accepted).

## 3. Mechanical checks

| Check | Result |
|---|---|
| `git grep` for hard-coded secrets (`api_key/secret/password/token = <value>`) | Clean (no matches outside env/ARN/placeholder shapes) |
| `eval`/`exec(` in service, py-common, custom-resource and script sources | None |
| f-string/concatenated SQL | None — every statement is a fixed literal with `%s` params (`db.py` L12, all handlers, `store.py`) |
| `npm audit --omit=dev` (root lockfile) | 0 vulnerabilities |
| `pip-audit` (root `uv.lock` export, `infra/lambda/seed`, `infra/lambda/m2m-provisioner`) | No known vulnerabilities |
| `npx cdk synth Galaxy-dev-Identity` | Succeeds; every `Validations`/cdk-nag finding acknowledged with a written reason (`identity-stack.ts` L375–454, `foundation-stack.ts` L63–68) |
| Frontend checks (localStorage tokens, `dangerouslySetInnerHTML`) | N/A — no UI in this change |
| IAM least privilege (CDK) | One gap — finding SR-04 |

## 4. Findings

### SR-04 — major — missing `cognito-idp:DeleteGroup` grant breaks role rename and leaves a stale privilege grant

- **Where:** `infra/lib/identity-stack.ts` L317–329 (identity Lambda
  cognito-idp statement) vs `services/identity-access/src/identity_access/roles.py`
  L219–226 (`patch_role` rename sequence) and `cognito.py` L66–67.
- **What:** `patch_role` renames a non-system role by creating the new Cognito
  group, re-adding the assigned members, then deleting the old group. The
  identity Lambda's execution role grants `AdminDisableUser`, `ListGroups`,
  `CreateGroup`, `AdminAddUserToGroup`, `AdminRemoveUserFromGroup`, `ListUsers`,
  `AdminGetUser`, `AdminCreateUser` — but **not** `cognito-idp:DeleteGroup`.
  The unit tests pass because the fake Cognito client does not enforce IAM.
- **Impact:** at runtime the rename fails with `AccessDenied` **after** the
  DSQL row is renamed, the new group is created and members are re-added —
  the API returns 500 while the old Cognito group survives **with all its
  members**. The old role grant therefore persists indefinitely (beyond the
  recorded 60-min token window): members of the stale group keep whatever the
  Cedar policies grant by that group name, and any future policy referencing
  the old name still permits. This breaks the threat model's T-12/T-13
  expectation that role changes take effect, and it is exactly the kind of
  IAM-completeness defect this review exists to catch. The failure is also
  operator-confusing (500 on a supported `PATCH /role/{id}` contract route).
- **Fix guidance (owner: devops-engineer):** add `cognito-idp:DeleteGroup` to
  the cognito-idp `PolicyStatement` on `identityFunction` in
  `infra/lib/identity-stack.ts`; re-run `cdk synth` (acknowledgements
  unaffected) and redeploy. Verify with a rename smoke against dev.

### SR-05 — minor — role-rename sequence is not failure-safe

- **Where:** `services/identity-access/src/identity_access/roles.py` L219–226.
- **What:** even with SR-04 fixed, any failure between the DSQL rename and the
  old-group delete (transient Cognito error, group already gone) leaves the
  split state described above: DSQL says the new name, the old group keeps its
  members. `delete_user_role` already documents best-effort group removal; the
  rename path has no equivalent compensation.
- **Fix guidance (owner: backend-developer):** make the rename failure-safe —
  e.g. delete the old group **before** migrating members (a failed delete then
  aborts before any membership change, and the DSQL rename can be retried), or
  compensate on failure (remove members from the new group and restore the old
  name), and log the divergence for operator follow-up. Add a unit test for the
  delete-failure path.

### SR-06 — minor — teardown runbook lacks the TM-06 cleanup steps the design promises

- **Where:** `docs/runbooks/deploy-dev.md` §5 (Rollback and teardown) vs
  `openspec/changes/add-identity-access/design.md` L531.
- **What:** the design records that `cdk destroy` leaves the non-CFN
  `galaxy-dev-m2m` client **and its Secrets Manager secret** (valid credentials)
  and may fail on the non-empty user pool, and that the teardown runbook "adds
  explicit cleanup: delete the galaxy Secrets Manager secret paths …, delete the
  orphaned `galaxy-dev-m2m` client via `cognito-idp`, and delete the seeded
  users before the user pool". The runbook as shipped covers only the baseline
  stack and has none of these steps (nor the user-pool caveat).
- **Fix guidance (owner: devops-engineer):** extend `docs/runbooks/deploy-dev.md`
  §5 with the identity-stack teardown steps: delete
  `galaxy/dev/identity/*` secret paths, delete the `galaxy-dev-m2m` client
  (`aws cognito-idp delete-user-pool-client`), delete seeded users
  (`galaxy-admin`, `galaxy-pm`) before `cdk destroy Galaxy-dev-Identity`, and
  note the user-pool non-empty caveat.

## 5. Notes (no action)

- The identity Lambda also carries `cognito-idp:AdminCreateUser` and
  `ListUsers`, which its handlers do not call (only the seed custom resource
  uses `AdminCreateUser`). This is Lambda role scoping — covered by the
  accepted SR-01 follow-up, not re-reported.
- `create_user_role` does not validate that the target user exists in Cognito
  before writing the DSQL row (a nonexistent user yields a 500 from
  `admin_add_user_to_group` with an orphaned assignment row). Admin-only
  surface, fails closed; a robustness item for the code reviewer, not a
  security defect.
- Cedar `adminFullAccess` evaluates `principal.roles.contains("admin")` for
  every principal; for a `Client` principal without a `roles` attribute this
  raises a policy-evaluation error, which the helper fails closed as a 503 —
  safe direction, consistent with the recorded inline-attribute fallback risk.

```handoff
status: CHANGES_REQUESTED
change: add-identity-access
stage: review-security
agent: security-reviewer
summary: Security review of add-identity-access against the threat model: all eight TM mitigations verified implemented (RS256 pinning + token_use + deterministic principal-kind rule, required-by-default auth, fail-closed Cedar, same-transaction audit with deny-preserving failure path, principal-scoped idempotency, two-layer IDOR, TM-04 patch allowlist, JWKS refetch bound, custom-resource secret hygiene); npm audit, pip-audit, secret/eval/SQL greps and cdk synth (Validations acknowledged) all clean. One major defect: the identity Lambda's IAM role lacks cognito-idp:DeleteGroup, so a role rename fails after applying its side effects and leaves the old Cognito group alive with all members — a stale privilege grant the unit tests cannot catch. Two minors: rename sequence not failure-safe, and the teardown runbook lacks the TM-06 cleanup steps the design promises.
artifacts:
  - openspec/changes/add-identity-access/factory/review-security.md
issues:
  - id: review-security-1
    severity: major
    owner: devops-engineer
    detail: infra/lib/identity-stack.ts L317-329 — add cognito-idp:DeleteGroup to the identity Lambda's cognito-idp PolicyStatement; patch_role (roles.py L219-226) calls delete_group on rename and currently fails with AccessDenied after the DSQL rename + new-group creation + member migration, leaving the old group with all members (stale privilege grant). Re-synth and verify a rename smoke against dev.
  - id: review-security-2
    severity: minor
    owner: backend-developer
    detail: services/identity-access/src/identity_access/roles.py L219-226 — make the role-rename Cognito sequence failure-safe (delete the old group before migrating members, or compensate on failure) so a mid-sequence failure cannot leave a split-brain state; add a delete-failure unit test.
  - id: review-security-3
    severity: minor
    owner: devops-engineer
    detail: docs/runbooks/deploy-dev.md §5 — add the identity-stack teardown cleanup the design promises (design.md L531): delete galaxy/dev/identity/* secret paths, delete the orphaned galaxy-dev-m2m client, delete seeded users before the user pool, and note the non-empty-user-pool caveat.
questions:
next: factory
```
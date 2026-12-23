# Deploy report: add-entity-audit-trail (tasks 10.1 + 10.2)

**Status: PASS — deployed to dev, migrations idempotent-verified, smoke 10/10 green, 8.3/8.4 local suites 23/23 green.**
Stage: deploy · agent: devops-engineer · date: 2026-12-23 · region: us-east-2 · profile: aws-toolkit

## 1. What was deployed

`Galaxy-dev-Identity`, `Galaxy-dev-ProductOrdering`, `Galaxy-dev-ProjectManagement`,
`Galaxy-dev-Orchestration` (one `cdk deploy`, dependency-ordered; the drifted dependency stacks —
Foundation/ComponentIdentities/EventHub/catalogs/ServiceOrdering — rode along and were refreshed).
All four target stacks are **UPDATE_COMPLETE** (Identity 05:36, ProductOrdering 05:44,
ProjectManagement 05:46, Orchestration 05:47 UTC; total deploy 801.5 s).

The change is **additive-only** — no new resource is created anywhere (rows in existing DBs, routes
on existing APIs, one env var). Per the pre-deploy changeset-accurate diff:

- **Identity:** four Lambda code-zip updates only (`M2MProvisioner`/`Migration`/`Seed`/
  `OrderOperationsSeed` — the new `galaxy_common.audit` module rides in every bundle). The
  `viewProductOrderData` Cedar action + the `productOrderAuditReadAccess` permit were **already live
  in dev** (deployed 2026-12-21, cumulative) — confirmed in the stack template and re-confirmed live
  (§3). No VP resource changed.
- **ProductOrdering / ProjectManagement / Orchestration:** Lambda code-zip updates (the audit module
  + the write/read hooks) + the migration custom resources re-running idempotently (§4).
- **No deletions, no live-resource replacements.** The only "may be replaced" entries are the
  migration/seed **custom resources** (a `contentHash` property added/changed) — the established
  idempotent re-run pattern: the CR `Delete` handler is a no-op and `Create` re-runs the ledger-guarded
  migration (verified per bundle). The `PlanItemFunction` durability synth annotation was a **false
  positive** — the changeset shows an in-place update (code zip), not a replacement; the `live` alias
  repoints to the newly published version (the standard version-publish pattern).

### Preflight — all green
- `aws sts get-caller-identity` — account 203407759531, `AccountFullAccessRole`, credentials live.
- `aws freetier get-account-plan-state` — `accountPlanType: FREE`, `ACTIVE`.
- `CDKToolkit` bootstrap present in us-east-2 (`CREATE_COMPLETE`).
- `npm run typecheck` — 60/60 workspaces pass. `npm run lint` — clean except the out-of-scope
  `services/identity-access` debt (§6, board m-2635).

### Synth + cdk-nag — clean
- `npx cdk synth` — synthesized, **nag-clean** (the only annotation is the pre-existing
  `Orchestration/PlanItemFunction` durability INFO, a false positive — see above).

## 2. Migration-bundle currency (the m-2473 lesson, re-verified before deploying)

The handoff flagged the migration entanglement: the `audit_record` migrations were already applied to
dev during the installed-base deploy, so the migration CRs must be **idempotent**, not re-apply. Before
deploying I verified every bundle is byte-current with `services/` (the m-2473 stale-bundle pattern):

- **product-ordering:** bundle already byte-identical with `services/product-ordering/migrations/`
  (0024/0025 present) + `outbox/` — no re-sync needed.
- **project-management:** bundle already byte-identical (0090/0091 present) + `outbox/` — no re-sync.
- **orchestration:** the bundle was **STALE** (stopped at 0020 — the same m-2473 pattern). Re-synced
  0021–0024 byte-identically from `services/orchestration/migrations/`; the parity test
  `test_bundled_sql_is_byte_identical_to_service_migrations` is green (full suite **11/11**). Committed
  `65768a56` (the test also counts `ALTER TABLE` migrations separately — 0024 is not a CREATE prefix).

## 3. Cedar authorization posture — confirmed live

The `viewProductOrderData` action + permit were already in dev (12-21). Re-confirmed against the live
policy store (`BjbiNEaHgmrgYgNCMyegvf`, policy `productOrderAuditReadAccess`):

```cedar
permit(principal, action == GalaxyIdentity::Action::"viewProductOrderData", resource)
when { principal is User && (principal.roles.contains("orderOperations")
     || principal.roles.contains("integrationEngineer")) };
```

`principal is User` only → **M2M/Client principals are implicitly denied** (no M2M grant — the
fail-closed posture); admin rides the delivered `adminFullAccess` blanket. The role-keyed
order-operations / integration-engineer grant is verified here and by the task-7.1 jest stack tests; no
seeded user carries those roles, so the runtime "allowed" leg is proven via admin (the blanket) and the
deny legs via `galaxy-pm` + M2M (§5).

## 4. Migration verification — idempotent, ledgered, no double-apply

Queried the live DSQL `schema_migrations` ledger (single `postgres` database, shared by all components)
after the deploy:

| Migration | Component | Applied at | Meaning |
|---|---|---|---|
| `0024_audit_record` | product-ordering | **2026-12-21 01:24** | installed-base deploy — **not re-applied** (timestamp unchanged) |
| `0025_idx_audit_record_entity` | product-ordering | **2026-12-21 01:24** | idempotent skip/re-verify |
| `0090_project_audit_record` | project-management | 2026-12-23 05:04 | PM-documents deploy — not re-applied |
| `0091_idx_project_audit_record_entity` | project-management | 2026-12-23 05:04 | idempotent skip/re-verify |
| `0021_orchestration_audit_record` | orchestration | **2026-12-23 05:47** | **genuinely new — applied by this deploy** |
| `0022_idx_orchestration_audit_record_entity` | orchestration | 2026-12-23 05:48 | new; async index job awaited |
| `0023_idx_orchestration_audit_record_order` | orchestration | 2026-12-23 05:48 | new; async index job awaited |
| `0024_alter_orchestration_plan_item_input_values` | orchestration | 2026-12-23 05:48 | new; nullable jsonb column |

- **Idempotency proven:** the already-applied 0024/0025 (product-ordering) and 0090/0091
  (project-management) carry their **original timestamps** — the migration CRs skipped/re-verified them
  without error (no double-apply). The genuinely-new orchestration 0021–0024 applied fresh; the async
  index jobs (0022/0023) were awaited (~30 s gap, consistent with `sys.wait_for_job`).
- **Tables exist:** `audit_record`, `project_audit_record`, `orchestration_audit_record` all present —
  **no `UndefinedTable`**. `orchestration_plan_item.input_values` is `jsonb`, nullable (matches the
  design — nullable, no DEFAULT).
- **No errors:** the migration-function logs (last hour) carry no `ERROR` / `UndefinedTable` /
  "does not exist" / `Traceback`; the Orchestration migration fn ran cleanly (46 s, normal REPORT).
- **Write path live:** `audit_record` already holds 98 rows (order activity since 12-21); the PM and
  orchestration audit tables are at 0 (their write hooks fire on the next PM command / plan transition —
  expected).

## 5. Endpoints + smoke (task 10.2) — 10/10 green

| Stack | ApiEndpoint |
|---|---|
| ProductOrdering | `https://2mqr2tfovf.execute-api.us-east-2.amazonaws.com` |
| ProjectManagement | `https://qxxnzyqq9c.execute-api.us-east-2.amazonaws.com` |
| Orchestration | `https://mcoxvpu404.execute-api.us-east-2.amazonaws.com` |
| Identity (user pool) | `galaxy-dev-users` |

Runner: `scripts/smoke_entity_audit_trail.py` (committed; re-runnable). Tokens: programmatic
`USER_PASSWORD_AUTH` sign-in as the seeded `galaxy-admin`/`galaxy-pm` users + client-credentials M2M
tokens (passwords/secrets from Secrets Manager — the tests/integration pattern). The smoke seeds +
activates a product spec, accepts a CPQ-shaped order through the sync intake, then reads the trail.

| # | Check | Result |
|---|---|---|
| 1-2 | spec seeded + active; order accepted (201) — the create path wrote the audit entry | PASS |
| 3a | admin reads the trail — 200, ≥1 `create` entry | PASS |
| 3a' | paging headers — `X-Total-Count: 1`, `X-Result-Count: 1` | PASS |
| 3b | customerProjectManager denied — **403**, zero entries (TMF `Error` body) | PASS |
| 3c | generic M2M client denied — 401 `InvalidAudience`, zero entries (fail closed) | PASS |
| 3c' | product-ordering M2M client denied — 401 `InvalidAudience`, zero entries (fail closed) | PASS |
| 3d | no token — 401 `MissingToken` (TMF `Error`) | PASS |
| 3e | `POST /auditRecord` — **405** `MethodNotAllowed` (append-only, V-1) | PASS |
| 4a | project-management audit read surface wired — 200 | PASS |
| 4b | orchestration audit read surface wired — 200 | PASS |

**V-2 (deny-path disclosure):** every deny body (3b/3c/3c'/3d) carries **zero entry content** — no
`recordedAt` / `actorId` / `newValues` leak; the existence check runs after authorization.

**M2M denial layer:** the product-ordering TMF API's authorizer accepts only the `client-web` (user)
audience, so M2M tokens are rejected fail-closed at the **authorizer boundary** (401 `InvalidAudience`)
before reaching Cedar. The Cedar `principal is User` permit (no M2M grant) is the second,
defense-in-depth layer — verified by the live policy (§3) + the task-7.1 stack tests. Either way the
posture is fail-closed with zero disclosure.

**8.3/8.4 suites (the local halves; their dev-legs are the smoke above):**
`uv run pytest tests/integration/test_entity_audit_trail_local.py tests/security/test_entity_audit_trail_security.py`
— **23 passed** (atomicity V-5, OCC retry, dedup D4, existence checks, PM scoping I-1, secret-guard
abort, spoofed-actor-header resistance). The contract suite (8.2) + the full local matrix are PASS per
`factory/test-report.md`.

## 6. Out-of-scope lint debt (board m-2635)

`npm run lint` fails on `services/identity-access/tests/` — 11 auto-fixable ruff `I001` (import-sort)
errors, pre-existing on main and unrelated to this change. `services/**` is outside the devops write
scope, so I raised **m-2635** (red-flag → backend-developer) with the one-command fix rather than edit
across scope. The three `infra/lambda/*-migrations` bundles' formatting debt (from
d4448720/626a55c4/35c2af7c) **was** fixed in scope (commit `bcc3151a`, formatting-only, zero behaviour
change). Everything in the deploy's own scope is lint/type/synth clean.

## 7. Idle-cost assessment

**No hourly-charged or idle-cost resources added.** The change is rows-in-existing-DBs + routes-on-
existing-APIs + one env var: no new Lambda (invoked on demand), no new queue, no new table, no new
endpoint. The DSQL cluster, API Gateways and Cognito pool are shared and pre-existing. The migration CR
re-runs are one-shot (scale-to-zero). Cost check: **clean**.

## 8. Rollback notes & cleanup

- **Rollback:** the stacks are UPDATE_COMPLETE. The change's deltas are additive (code zips + idempotent
  migration re-runs); a rollback is `npx cdk deploy <stacks>` against the pre-change template. The
  audit rows are inert and may remain (design › Migration Plan step 4 — migrations are additive and
  never block a rollback of the write hooks; a rolled-back write path simply stops appending). No
  destructive step exists anywhere.
- **Cleanup command:** `npx cdk destroy Galaxy-dev-Identity Galaxy-dev-ProductOrdering Galaxy-dev-ProjectManagement Galaxy-dev-Orchestration --profile aws-toolkit`
  (full teardown list: `docs/runbooks/deploy-dev.md`). The smoke's seeded spec + orders are disposable
  demo data in the shared DSQL cluster.

## 9. Artifacts & board

- Commits: `65768a56` (orchestration bundle re-sync + parity test), `bcc3151a` (infra-bundle lint
  fixes), `4c230651` + the 3c' refinement (smoke script), tasks 10.1/10.2 ticked, this report.
- `infra/cdk-outputs.dev.json` — refreshed via `node scripts/merge-cdk-outputs.mjs` (**merge, never
  clobber** — m-2515 lesson applied; 24 stacks preserved; the deploy ran **without** `--outputs-file`).
- `scripts/smoke_entity_audit_trail.py` — the re-runnable task-10.2 smoke.
- Board: m-2635 (red-flag → backend-developer, identity-access lint debt); review-request →
  code-reviewer (the deploy-stage infra + smoke changes); m-2473 / m-2515 fixes re-verified in this
  deploy (bundle byte-current; merge pattern applied).
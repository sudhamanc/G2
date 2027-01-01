# Deploy report: add-user-groups

Status: **BLOCKED** — the dev release stopped at the release safety check (uncommitted product files) with exit code **3**. No stack was deployed; dev is untouched.

Run: `2961e6b2-9793-441b-ae0f-9d9cae0485a6` · attempt 1 · 2026-12-31
Checkout: branch `change/add-user-groups` · commit `bf9dee55` · worktree `add-user-groups`

## Secret-scan gate — FAILED WITH ACCEPTED FINDINGS (human decision)

The secret-scan gate could not run live in the previous attempt (exit 2, Langfuse HTTP 429 Too Many Requests). Per the project owner's authoritative decision, the live scan was **not** run again for this change. The deploy report records the result as **FAILED WITH ACCEPTED FINDINGS**, not clean:

- The full scan was completed outside this session with the gate's `--trace-file` mode on all 13,955 Langfuse observations (2026-12-11 to 2026-12-29).
- It exited **1** (at least one unaccepted hit reported by the scanner), so the raw result is FAILED.
- Findings accepted by the human:
  - 1,761 keyword-secret-value matches are text already masked as `[REDACTED]`;
  - 71 bare-secret-token matches are commit ids, paths, tracked or public text, and generated CDK resource names;
  - 2 matches are the fixture AWS keys from the repository's own tests.
- No real secret was found, and no observation comes from this change.
- The scanner defects (re-matching masked text and exceeding the Langfuse request limit) will be fixed separately; the scanner was not changed in this change.
- This decision covers the secret scan only; every other gate stands.

## Release

Command run exactly once from this change's own checkout:

```bash
node scripts/release.mjs apply --target=dev
```

Exit code: **3** (stop by a safety check — commit needed). Exact printed text:

```text
STOPPED
Commit these first, so the release can be traced: CHANGELOG.md, apps/studio/src/App.tsx, apps/studio/src/lib/api/clients.tsx, apps/studio/src/lib/auth/config.ts, apps/studio/src/router.tsx, apps/studio/src/routes/RootLayout.tsx, apps/studio/src/test/auth.test.tsx, apps/studio/src/test/helpers.tsx, apps/studio/src/test/runtimeConfig.test.ts, apps/studio/src/test/studioFoundation.test.tsx and 99 more
```

Cause: the change's implementation files in this worktree are uncommitted (83 modified and 264 untracked paths at `bf9dee55`, including product files outside the release script's records-excluded directories). The release requires them committed so the release can be traced. The factory handles git writes; no commit was made by this agent. The stop happened before plan/deploy; no change set was created and no stack was changed.

- Stacks updated: none. Dev untouched.
- `infra/cdk-outputs.dev.json`: not produced by this attempt.
- `npm run synth --workspace @galaxy/infra` preflight: not run (the release stopped at the source check).
- Live smoke, real Verified Permissions checks, dev-cluster DSQL checks, `GALAXY_POLICY_FORCE_FAIL` check and no-order/CPQ `targetUrl` check: not run.

### Next step to release

Factory commits the change's files in this checkout on branch `change/add-user-groups`, then reassigns the deploy stage to rerun exactly `node scripts/release.mjs apply --target=dev` once.

## Planned stacks and release order (not yet executed)

1. `Galaxy-dev-Identity` — additive Cedar actions/types/policies, migrations 0015–0021, seed `customerProjectManager` role record.
2. `Galaxy-dev-IdentityAccess` — eight new routes on the existing router Lambda.
3. `Galaxy-dev-WebHosting` — Studio forwarding of `/tmf-api/identityAccessManagement/*` and runtime config.

## Cost / idle note (nothing deployed)

No hourly-charged or always-on resource, no new queue, secret, table, function or stack is introduced by this change (idle cost ≈ $0). No deployment ran, so no cost change occurred.

## Rollback and cleanup (not applicable — nothing was deployed)

- Rollback guidance for a future release (additive change): redeploy the previous stack versions; new tables/rows remain harmlessly; removing the additive permits fails closed; no data migration down.
- Dev cleanup command is human-only and was **not** run: `node scripts/release.mjs teardown --target=dev` (run in a terminal; prompts for confirmation). No teardown or delete command was run.

## Live verification and defects

No defects routed because no live verification ran. Tasks 10.1 and 10.2 remain open until the release exits 0 and the live checks complete.

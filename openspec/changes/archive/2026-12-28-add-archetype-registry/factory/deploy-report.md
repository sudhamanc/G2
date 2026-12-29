# Deploy report — add-archetype-registry (dev, us-east-2)

**Stage:** deploy · **Date:** 2026-12-28 (US Eastern) · **Release command:**
`node scripts/release.mjs apply --target=dev` · **Verdict:** **PASS**

Released from `main` together with the other finished features. This report was
written by the reconciliation session, not by a factory run. The factory's
evidence receipts were issued on the feature branch before the merge, so
`evidence check` has nothing for `main`. The merged tree was checked by re-running
the package, contract, security, infra and UI suites.

## Stacks

`Galaxy-dev-ServiceCatalog`, `Galaxy-dev-ProductCatalog`, `Galaxy-dev-Identity`.

All are `UPDATE_COMPLETE`. The first run stopped at Orchestration: migration 0025
put a `CHECK` inside `ADD COLUMN`, which Aurora DSQL rejects. CloudFormation
rolled that stack back, and `f1aece7a` moved the checks to migrations 0045–0048.

## Smoke results

`scripts/smoke_archetype_registry.py`: **32 of 32 checks pass**. An earlier run
failed three checks because the project allows 10 concurrent Lambdas and other
suites were running at the same time. The one archetype that run left active was
retired through the API.

The older dev smokes and integration tests created product specifications without
an archetype, which this change makes mandatory. They now declare one.

## Cost and cleanup

No new resource has an hourly charge. Keep or tear down is the project owner's
decision. Teardown is `node scripts/release.mjs teardown --target=dev`, run by a
person in a terminal.

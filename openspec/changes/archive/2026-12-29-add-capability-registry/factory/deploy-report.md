# Deploy report — add-capability-registry (dev, us-east-2)

**Stage:** deploy · **Date:** 2026-12-28 (US Eastern) · **Release command:**
`node scripts/release.mjs apply --target=dev` · **Verdict:** **PARTIAL — deployed, one smoke leg outstanding**

Released from `main` together with the other finished features. This report was
written by the reconciliation session, not by a factory run. The factory's
evidence receipts were issued on the feature branch before the merge, so
`evidence check` has nothing for `main`. The merged tree was checked by re-running
the package, contract, security, infra and UI suites.

## Stacks

`Galaxy-dev-IntegrationHub`, `Galaxy-dev-Orchestration`, `Galaxy-dev-Identity`.

All are `UPDATE_COMPLETE`. The first run stopped at Orchestration: migration 0025
put a `CHECK` inside `ADD COLUMN`, which Aurora DSQL rejects. CloudFormation
rolled that stack back, and `f1aece7a` moved the checks to migrations 0045–0048.

## Smoke results

`scripts/smoke_capability_routing.py`:

| Leg | Result |
|---|---|
| 1–4: registry create and read, versions, resolution, role and token refusals, M2M access | **46 of 46 checks pass** (`--legs 1,2,3,4 --system-a integration-hub-stub --system-b nrm-simulator`) |
| 5 (order routed by capability, manual task, vendor swap) and `perf` | **Not run** |

Leg 5 and `perf` need the Cosmos and OSO simulators in the integration registry.
The simulators are deployed, but registering them (entries, mappings and two
mirrored API-key secrets) belongs to `wire-walking-skeleton-demo`, which has not
started. The design assumed they were already registered.

On 2026-12-29 the project owner moved leg 5 and `perf` to `wire-walking-skeleton-demo`,
which registers the simulators. They are not waived: routing a real order by capability
is unproven in dev until they pass there.

## Cost and cleanup

No new resource has an hourly charge. Keep or tear down is the project owner's
decision. Teardown is `node scripts/release.mjs teardown --target=dev`, run by a
person in a terminal.

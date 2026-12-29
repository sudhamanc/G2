# Deploy report — add-four-date-model (dev, us-east-2)

**Stage:** deploy · **Date:** 2026-12-28 (US Eastern) · **Release command:**
`node scripts/release.mjs apply --target=dev` · **Verdict:** **PASS**

Released from `main` together with the other finished features. This report was
written by the reconciliation session, not by a factory run. The factory's
evidence receipts were issued on the feature branch before the merge, so
`evidence check` has nothing for `main`. The merged tree was checked by re-running
the package, contract, security, infra and UI suites.

## Stacks

`Galaxy-dev-Orchestration`, `Galaxy-dev-ProductOrdering`, `Galaxy-dev-ProjectManagement`.

All are `UPDATE_COMPLETE`. The first run stopped at Orchestration: migration 0025
put a `CHECK` inside `ADD COLUMN`, which Aurora DSQL rejects. CloudFormation
rolled that stack back, and `f1aece7a` moved the checks to migrations 0045–0048.

## Smoke results

`scripts/smoke_orchestration_deploy.py` ran an order from capture to completion
(6 of 6 plan items), a failed item recovered by operator retry, and a cancel
callback. The jeopardy leg is a probe only: the stub completes the step before a
jeopardy timer can fire, so raise and clear were not seen in dev.

Reading the completed plan back showed the change's fields live: `acceptanceDate`
and `leadTimeDays` (14) on the plan, and per item `slaBasisDate` with
`slaBasisSource: leadTimeFallback`, `forecastDate` equal to `actualDate`,
`derivedStatus: complete`, `atRisk: false`, `overdue: false`.

Not exercised in dev: a forecast slipping past its committed date. Automated tests
cover it.

## Cost and cleanup

No new resource has an hourly charge. Keep or tear down is the project owner's
decision. Teardown is `node scripts/release.mjs teardown --target=dev`, run by a
person in a terminal.

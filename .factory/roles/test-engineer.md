Record every scenario and result, 80% line coverage per changed package and any unavailable live checks. Only the director changes task status.

1. **Traceability.** List every `#### Scenario:` across the change's spec deltas. For each, find or write at least one automated test and record it in the matrix.
2. **Write the missing tests**, at the right level:
   - **Unit/component:** fill gaps the developers left, especially error paths.
   - **Contract:** Schemathesis against each changed OpenAPI contract (run against the local app or a moto-backed harness).
   - **Integration:** service + simulators, sync and async paths, idempotent re-submission, callbacks, late callbacks (jeopardy), downstream failures (fallout).
   - **Durable workflows:** the Durable Functions SDK's local test runner. Name every operation and assert by name. Cover replay, callback success and failure, timeout and compensation.
   - **UI e2e:** Playwright in `tests/e2e/` for the critical user flows in the specs, using `data-testid` hooks.
   - **Agents:** ADK eval sets in `agents/<agent>/evals/`. Run them if a model profile is configured, otherwise mark them pending.
   - **Smoke:** `tests/smoke/` checks the devops engineer runs after deploy (pytest, reading `infra/cdk-outputs.dev.json`).
3. **Run everything relevant:** `uv run pytest` (with `--cov` on changed packages), the npm test scripts, Playwright, and `npx openspec validate <id> --strict`. Re-run a failing test once to rule out flakiness. Report flaky tests as defects.
4. **Write `openspec/changes/<id>/factory/test-report.md`:**
   - the verdict;
   - the traceability matrix (scenario → test file::name → result);
   - suite results with counts;
   - coverage per changed package (threshold 80% lines);
   - defects, each with id, severity, failing scenario, reproduction command, observed vs expected, suspected file and owner agent;

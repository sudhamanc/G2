---
name: Galaxy testing
description: Galaxy's testing strategy. Covers test levels and tools (pytest, Schemathesis, the durable local runner, simulators, Vitest, Playwright, ADK evals, smoke tests), folder conventions, commands, the scenario traceability matrix, coverage thresholds and the test-report format. Load when writing or running tests.
---

# Testing in Galaxy

The **specs are the oracle**. Every `#### Scenario:` in a change's spec deltas must map to at least one passing automated test before the change can be archived.

## Levels, tools and locations

| Level | Tool | Location | Notes |
|---|---|---|---|
| Unit (Python) | pytest, hypothesis, moto | `services/<c>/tests/unit/`, `packages/py-common/tests/`, `simulators/<s>/tests/` | Written by developers with each task |
| Durable workflows | Durable Functions SDK local test runner | `services/orchestration/tests/workflows/` | Name every operation and assert by name. Cover replay, callbacks, timeouts, compensation, control commands and rollover |
| Contract | Schemathesis | `tests/contract/` | Against each changed OpenAPI contract (local app harness, or the dev URL after deploy) |
| Integration | pytest + simulators | `tests/integration/` | Sync and async paths, idempotent re-submission, callbacks, jeopardy, fallout and cancel before/after PONR |
| UI component | Vitest + Testing Library + axe | `apps/*/src/**/*.test.tsx`, `packages/ui-kit/**/*.test.tsx` | Includes accessibility checks |
| UI e2e | Playwright | `tests/e2e/` | Critical user flows from the specs, using `data-testid` hooks and simulator-driven data |
| Agents | ADK eval | `agents/<a>/evals/` | Tool choice, authorization refusals, prompt-injection resistance |
| Smoke (post-deploy) | pytest | `tests/smoke/` | Reads `infra/cdk-outputs.dev.json`. Quick, read-mostly, safe to re-run |

## Commands (run from the repository root)

- Python: `uv run pytest <path> -q --cov=<package> --cov-report=term-missing`
- Lint and types: `uv run ruff check`, `uv run mypy --strict <package>`
- Contract: `uv run schemathesis run contracts/openapi/<c>.yaml --url <base-url> --checks all`
- UI: `npm run test -w <workspace>`, `npx playwright test`
- Agents: `adk eval <agent-path> <evalset>` (needs a configured eval model profile)
- Specs: `npx openspec validate <change-id> --strict`

Tests that need AWS use moto or local fakes. The only exceptions are tests explicitly marked `@pytest.mark.cloud`, which run against the dev environment after deploy.

## Test design rules

- Name tests after the scenario they prove: `test_<capability>__<requirement_slug>__<scenario_slug>`.
- Assert observable behavior (responses, state, emitted events), never private implementation details.
- Use deterministic simulators (fixed seed and scenario) and frozen time for timers and jeopardy. No sleeps. Use durable test-runner time control or fake clocks.
- Each test sets up its own data and cleans up after itself.
- **Flaky tests:** re-run once. If a test still fails intermittently, it is a defect. Never quarantine silently.

## Coverage

At least **80% line coverage** on every changed package, with error paths covered. Report coverage per package.

## `factory/test-report.md` format

```markdown
# Test report: <change-id>
Verdict: PASS | FAIL
Run: <UTC timestamp> · <git sha if available>

## Traceability
| Capability | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|

## Suites
| Suite | Passed | Failed | Skipped | Duration |

## Coverage
| Package | Lines % | Notes |

## Defects
| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner |

## Agent evals
<status per agent, or "pending model profile">
```

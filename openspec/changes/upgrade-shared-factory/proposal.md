# Proposal

## Why

A change can satisfy every proposed test yet miss a Galaxy operator's original goal. Confirm the intended outcome before design and retain verified review corrections for human evaluation on future work.

## What Changes

- Pin the shared Factory to [84f812b](https://github.com/sudhamanc/factory/commit/84f812b183e4032f4e7aa787e76f3eddaa8aa9ce) and regenerate the neutral Galaxy agents and commands.
- Add an independent, read-only spec validator with Galaxy guidance. Tie tests and both reviews to a current decision.
- Expose project-local review lessons through the existing coordinator dashboard.

## Capabilities

### New Capabilities

- Add two requirements to `factory-integration`, introduced by the pending `migrate-shared-factory` change. These additions do not replace its requirements.

### Modified Capabilities

None in the archived baseline.

## Impact

Only delivery tooling and its dashboard change. No Galaxy runtime components, TMF Open APIs, contracts, events, data tables, customer interfaces, product agents, MCP tools or simulators change.

## Out of scope

- Automatic prompt updates or authorization changes based on lessons.
- Rewriting existing work, project guidance, tracing or archived approvals.

## Assumptions

Feature checkouts include an independently confirmed Markdown source for the user's goal. Missing intent pauses the affected feature.

## Demo story

Compare an order cancellation proposal against an operator's documented cutoff and examine a counterexample at the cutoff. Inspect a verified review correction in Insights and see how reopening the finding withdraws the suggestion.

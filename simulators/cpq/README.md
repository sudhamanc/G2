# CPQ simulator (`simulators/cpq`)

The platform's first delivered simulator (ADR-0008): a deployable stand-in for
the sales CPQ system. It submits multi-site, template-built, idempotent TMF622
v5 `ProductOrder` resources to a configurable order-intake target over sync
REST and an async channel, recording every submission.

- Control API: `/_sim/cpq/*` (contract `contracts/openapi/simulators/cpq.yaml`),
  admin-protected (handler-side Cognito JWT + `admin` role check).
- Run state: DynamoDB `cpq-simulator-state` (config, templates, scenarios,
  submission records with TTL).
- Scenarios: `happy`, `invalid-payload`, `duplicate-submission`, `revision`,
  `cancellation`, `slow`, `downstream-error` — seeded, deterministic under the
  configured seed.
- Full documentation lands with task 8.1 (tech-writer).

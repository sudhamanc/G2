# Email capture simulator

Stands in for a real mail system for the **notifications** component's
`capture` email transport (add-notification-service — ADR-0008 shape; the
inventory simulator's precedent). Non-production: it records what the
transport sends so tests and demos can assert on captured content without a
real mail system, and scripts failures for the bounded-retries demo.

## Surfaces (contract: `contracts/openapi/simulators/email-capture.yaml`)

### Capture API — `/v1/emails` (API-key authenticated, TM-1/V-7)

- `POST /v1/emails` — the `capture` transport's send endpoint. Records
  exactly one message per transport send (`{to, from, subject, body,
  correlationId}` recorded verbatim; closed payload — an unknown attribute
  is a vendor-style 400). Under `reject-all` every capture is rejected with
  a vendor-style 503 and records nothing; under `slow` the response carries
  the configured latency.
- `GET /v1/emails` — the inbox page (newest first), `to` / `subjectContains`
  filters, `offset`/`limit` paging, `X-Total-Count`/`X-Result-Count` headers.
  This is the tests'/demos' assertion surface.
- `GET /v1/emails/{id}` — one captured email.

**Auth:** every `/v1` operation requires the shared `X-Api-Key` (the
endpoint is public — no VPC per AGENTS.md §7 — so the key IS the auth; the
inventory simulator's `apiKeyAuth` precedent). The key lives **only** in
Secrets Manager (`galaxy/dev/email-capture-simulator/api-key`, provisioned
by CDK — task 8.2), is compared in **constant time** and is never logged,
echoed or hard-coded. A missing or wrong key is a vendor-style 401.

### Control API — `/_sim/email` (admin-protected)

- `GET /_sim/email/config` — the current configuration.
- `POST /_sim/email/config` — set the scenario (`happy` / `reject-all` /
  `slow`) and/or `latencyMs` (0–30000); **mid-run switchable**, no
  redeployment (the bounded-retries demo: `reject-all` while the consumer
  exhausts its attempts, then `happy` before the operations resend).
  Invalid configuration is a TMF-shaped 400 and the previous configuration
  remains in effect. `Idempotency-Key` required.
- `POST /_sim/email/reset` — the deterministic seed for tests: empty inbox
  + default config (`happy`, no latency). `Idempotency-Key` required.

Auth: Cognito JWT + the delivered `admin` role (handler-side check, fail
closed; no new Cedar policy). TMF-shaped control errors.

## Run state

In-memory per warm environment (ephemeral run state — nobody else reads it;
a cold start begins empty, so tests/demos reset first). The simulator
publishes **no** hub events.

## Full documentation

The component README (`services/notifications/README.md`) and the demo doc
(`docs/demo/add-notification-service.md`) carry the full story (tech-writer,
task 10.1).
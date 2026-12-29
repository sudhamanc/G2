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

## Configuration

| Variable | Purpose |
|---|---|
| `SIM_API_KEY_SECRET_ARN` | the API-key secret to read (default `galaxy/dev/email-capture-simulator/api-key`; CDK-provisioned — the value is generated, stored in Secrets Manager only, never in code, the repo or logs, V-7). Read at run time, cached per warm environment (rotation picked up within the 5-minute cache TTL), compared in constant time, never logged or echoed. |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | the control API's Cognito JWT verification (platform standard) |

No SSM parameters, no other secrets.

## Run and test locally

From the repo root (installs every workspace member + the dev tooling):

```bash
uv sync --all-packages
```

From this directory:

```bash
uv run pytest -q                          # unit tests (no AWS: fakes) — 22
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

The contract suite (Schemathesis against
`contracts/openapi/simulators/email-capture.yaml`, including the 401 on
missing/wrong key on all three capture ops and the control-API auth) lives
at the repo root:

```bash
uv run --with schemathesis pytest \
  tests/contract/test_notifications_email_capture_contract.py -q
```

## Links

- Contract: [`contracts/openapi/simulators/email-capture.yaml`](../../contracts/openapi/simulators/email-capture.yaml)
- Consumer component (the `capture` transport): [`services/notifications/README.md`](../../services/notifications/README.md)
- Spec: [`specs/notifications`](../../openspec/changes/archive/2026-12-25-add-notification-service/specs/notifications/spec.md)
- Demo (the bounded-retries leg scripts `reject-all` → `happy` here): [`docs/demo/add-notification-service.md`](../../docs/demo/add-notification-service.md)
- Deploy/teardown: [`docs/runbooks/deploy-dev.md`](../../docs/runbooks/deploy-dev.md) (§3q, §5)
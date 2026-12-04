---
name: Galaxy integration hub
description: How Galaxy integrates with external systems (Cosmos, OSO, NRM, inventories, CPQ) and onboards new ones live. Covers the system registry, generic connectors and transports, JSONata mappings, callbacks and correlation, polling, auth, SSRF guard, rate limits and the simulators. Load for any connector, simulator or onboarding work.
---

# Integration hub

Goal: **any new fulfillment, billing or inventory system can be onboarded and used in a live demo through configuration only.** Code is needed only for a new transport or auth type.

## System registry (owned by `integration-hub`)

```yaml
id: cosmos                       # unique, kebab-case
displayName: Cosmos
kind: fulfillment                # fulfillment | billing | inventory | party | cpq
mode: simulator                  # simulator | live: switching this is the demo moment
baseUrl: https://...             # validated against the SSRF guard
openApiRef: s3://.../cosmos.yaml # uploaded spec, used for mapping suggestions and contract checks
auth: { type: oauth2-client-credentials, tokenUrl: ..., scopes: [...], secretArn: arn:aws:secretsmanager:... }
                                 # types: none | api-key (header name) | basic | oauth2-client-credentials
callback: { mode: webhook, verification: hmac-sha256, secretArn: ... }  # or oauth-bearer
timeouts: { connectMs: 3000, readMs: 15000 }
retry: { maxAttempts: 5, initialInterval: PT2S, backoffCoefficient: 2.0, maxInterval: PT5M }
rateLimit: { requestsPerSecond: 10, burst: 20 }
operations:
  activateService: { method: POST, path: /services/activations, completion: callback, requestMapping: cosmos/activate-req, responseMapping: cosmos/activate-resp, externalRefPath: "$.activationId" }
  getActivation:   { method: GET,  path: /services/activations/{id}, completion: sync, responseMapping: cosmos/status }
health: { path: /health, intervalMinutes: 5 }
```

Registry entries are versioned and audited. Secrets are referenced by ARN only. Studio writes the secret value straight to Secrets Manager and never displays it back.

## Connectors (transports)

| Transport | Outbound | Completion |
|---|---|---|
| `rest-sync` | HTTP request → response mapped to a result | Immediate |
| `rest-callback` | HTTP request returns an external ref | System POSTs to `/callbacks/{systemId}`, mapped via the correlation table |
| `rest-poll` | HTTP request returns an external ref | Wait-for-condition polling of the status operation |
| `queue` | Message to an SQS queue or EventBridge bus the system consumes | Reply event or callback |

All connectors share one interface:
- **Input:** `invoke(system_id, operation, payload, idempotency_key, correlation_id)`.
- **Output:** a `ConnectorResult(status: completed|accepted|failed, external_ref, data, error)`.

Errors are classified as **retryable** (timeouts, 429, 5xx) or **non-retryable** (4xx validation and auth). Durable steps own the retries (see `galaxy-durable-functions`). Connectors never retry on their own beyond one immediate connection retry.

## Mappings

- **JSONata** templates convert between the TMF/Galaxy model and system payloads. They are stored as versioned registry artifacts and edited in Studio with a live preview: the JS `jsonata` library in the browser, and a maintained Python JSONata implementation on the server (verify the package before adopting it).
- Mapping expressions run only against data. They never get network or file access, and evaluation has a time limit.
- **Onboarding assist:** the integration-onboarding agent reads the uploaded OpenAPI and proposes request/response mappings and `externalRefPath`. A human accepts each proposal in Studio.

## Callbacks and correlation

- **Endpoint:** `POST /callbacks/{systemId}`. It verifies the HMAC signature (`X-Galaxy-Signature`, timestamped, with a 5-minute replay window) or the OAuth bearer token, then validates the payload against the response mapping.
- **Lookup:** the DynamoDB `callback_correlation` table (`pk = systemId#externalRef`, TTL) gives the durable `callbackId`. The endpoint then completes the durable callback with `{kind: "result", ...}`.
- **Unknown or late refs** are stored for audit and answered `202`. Duplicates are idempotent.

## Security

- **SSRF guard:** only `https` URLs whose resolved IPs are public. Block private, loopback, link-local, metadata (`169.254.169.254`) and unique-local ranges, and re-check on every DNS resolution. In `live` mode, only registered hosts are allowed.
- **Logging:** never log full payloads that could hold customer data. Use redacted summaries plus payload hashes.

## Rate limiting and health

- **Rate limits:** a per-system token bucket (DynamoDB conditional updates). Throttled calls surface as retryable.
- **Health checks:** scheduled health checks update the system status shown in Studio. An unhealthy system raises a warning, but calls are still attempted.

## Simulators (`simulators/<system>`)

- **Systems:** `cpq` (submits TMF622 orders, sync or async, including revisions and cancels), `cosmos`, `oso`, `nrm` and `inventories` (TMF637/638/639 shapes).
- **APIs:** vendor-like, each with its own contract in `contracts/openapi/simulators/`. They deliberately differ from TMF, so mappings matter.
- **Control API** (`/_sim/*`, admin-auth only):
  - scenario selection (`happy`, `slow`, `flaky`, `reject`, `never-callback`, `partial`);
  - latency, failure rate and callback delay;
  - reset and seed data;
  - a deterministic seed for tests.
- **Callbacks** go to Galaxy's callback endpoint with proper HMAC, exactly like a real system would.
- **Deployment:** simulators are deployed like real systems, with their own API Gateway, so the registry can point at them by URL.

## Live onboarding demo path

1. Register the system and upload its OpenAPI.
2. The agent proposes mappings, and a human accepts them.
3. Test call (`rest-sync` health or dry run).
4. Bind the system to a pattern step in Studio (or swap a step's `system`).
5. Submit an order from the CPQ simulator.
6. Watch it in the Project Portal.
7. Flip `mode` from `simulator` to `live`. No deploy is needed.

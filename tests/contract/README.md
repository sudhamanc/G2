# Contract tests (`tests/contract/`)

Schemathesis runs against the repository's OpenAPI contracts. Each contract
gets one test module that exercises the real handler code through a local
harness — no AWS account, no network, deterministic.

## `health.yaml` — the platform health endpoint

- `test_health_contract.py` drives the real `services/health` Lambda handler
  through the WSGI adapter in `health_wsgi.py` (API Gateway proxy event in,
  proxy result out) and validates every generated request/response against
  `contracts/openapi/health.yaml`: status-code conformance, content type and
  the `HealthStatus` response schema (`status` const `"ok"`, non-empty
  `version`, `additionalProperties: false`).

Run from the repository root:

```sh
uv run --with schemathesis pytest tests/contract -q
```

Schemathesis is provided ephemerally (`--with`) so the committed `uv.lock`
and `package-lock.json` stay untouched; it is not a runtime dependency of
any service.

### The 500 path is covered by unit tests, not here

The contract's `500` response is reachable **only** through the test-only
`HEALTH_FORCE_FAIL` toggle or a missing `BUILD_VERSION` environment
variable. Neither exists in a healthy deployment: the CDK stack never sets
the toggle (asserted in `infra/test/baseline-stack.test.ts`, threat model
TM-02) and `BUILD_VERSION` is injected at synth time. The harness therefore
always runs the healthy configuration and the contract test exercises the
**200 path** only. The 500 path (TMF `Error` subset body: non-empty `code`
and `reason`) is covered by the handler's unit tests in
`services/health/tests/test_handler.py`:

- `test_forced_failure_returns_500_tmf_error`
- `test_missing_build_version_returns_500`
- `test_empty_build_version_returns_500`

### Against the deployed endpoint (post-deploy, task 7.1)

Once `Galaxy-dev-Baseline` is deployed, the same contract can be run against
the live endpoint:

```sh
uv run --with schemathesis schemathesis run contracts/openapi/health.yaml \
    --url "<HealthEndpointUrl from infra/cdk-outputs.dev.json, minus /health>" \
    --checks all
```
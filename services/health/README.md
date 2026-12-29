# `services/health` — platform liveness probe

The first `services/` member: a minimal Python 3.13 Lambda handler behind an
API Gateway HTTP API route (`GET /health`), deployed by the `Galaxy-dev-Baseline`
stack. It is the smoke-test target and the first end-to-end proof that the
pipeline works. Pure stdlib — no runtime dependencies.

## Handler contract

Contract: [`contracts/openapi/health.yaml`](../../contracts/openapi/health.yaml)
(`GET /health`, operationId `getHealth`).

| Response | Body | When |
|---|---|---|
| `200` | `{"status": "ok", "version": "<BUILD_VERSION>"}` | Self-test passes and `BUILD_VERSION` is set |
| `500` | TMF `Error` subset: `code` (`"500"`) and `reason` (`"InternalServerError"`) always present and non-empty, plus `message` and `status` | Self-test fails (see below) |
| `429` | API Gateway default body | Stage throttle exceeded (50 r/s, burst 100) |

Other HTTP methods are rejected at the API Gateway edge (only `GET` is routed).
The response never contains secrets or PII — only `status` and `version`
(public-class information).

## Environment variables

| Variable | Set by | Purpose |
|---|---|---|
| `BUILD_VERSION` | The stack, at synth time (`git describe --always --dirty`, fallback `0.0.0-dev` — see `infra/lib/build-version.ts`) | The `version` field of the 200 response. Never hard-coded in code. Missing or empty → 500. |
| `HEALTH_FORCE_FAIL` | **Nobody in a deployment.** Test-only toggle: `HEALTH_FORCE_FAIL=true` makes the self-test raise, producing the 500 response. Unit tests set it via `os.environ`; a CDK assertion test (TM-02 guard in `infra/test/baseline-stack.test.ts`) proves the deployed function never carries it. |

The self-test is deliberately minimal: the forced-failure toggle plus the
`BUILD_VERSION` presence check. There is nothing external to probe yet.

## Run and test locally

From the repo root (the workspace is discovered automatically):

```bash
npm run test          # runs this workspace's pytest among all workspaces
```

Or directly, from this directory:

```bash
uv run pytest -q                          # unit tests
uv run pytest -q --cov=galaxy_health      # with coverage
uv run ruff check . && uv run mypy --strict src
```

Invoke the handler locally (no AWS needed):

```bash
uv run python -c "
from galaxy_health.handler import handler
import os; os.environ['BUILD_VERSION'] = 'local-dev'
print(handler({}, None))"
```

The handler is bundled into the Lambda asset by `GalaxyPythonFunction`
(uv local bundling with Docker fallback — see `infra/README.md`).

## Links

- Contract: `contracts/openapi/health.yaml`
- Change: `openspec/changes/archive/2026-12-04-add-platform-baseline/` (proposal, design, specs,
  `factory/test-report.md`)
- Deploy runbook: `docs/runbooks/deploy-dev.md`
# Changelog

One entry per change, newest first. Capability names follow the OpenSpec
spec folders (AGENTS.md §2.1).

## add-platform-baseline (2026-12-04)

### Added

- **Platform baseline** (shared platform infrastructure, no §2.1 capability):
  - CDK app (`infra/`) deploying to the dev environment in us-east-2:
    `Galaxy-dev-Baseline` stack with a health workload (API Gateway HTTP API
    → Python 3.13 arm64 Lambda), synth-time region-confinement and
    required-tags aspects, cdk-nag compliance gate, mandatory
    `project`/`env`/`component` tagging.
  - Health endpoint (`services/health`, `GET /health`, contract
    `contracts/openapi/health.yaml`): liveness probe returning
    `{"status":"ok","version":<git-sha>}`; the smoke-test target.
  - One-command repository tooling: uv workspace (Python) + npm workspaces
    (TypeScript) with glob auto-discovery; root `lint` / `typecheck` /
    `test` / `check` / `infra:check` / `smoke` scripts.
  - Post-deploy smoke test (`scripts/smoke-test.mjs`): polls the health
    endpoint until the contract is satisfied; the deploy gate.
  - Docs: `infra/README.md`, `services/health/README.md`, root `README.md`
    tooling section, `docs/runbooks/deploy-dev.md`,
    `docs/demo/add-platform-baseline.md`.
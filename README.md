# Galaxy 2.0

TMF-standards order management system (OMS) for complex managed enterprise
orders — a showcase built by the opencode software factory in this repo.
Read [`AGENTS.md`](AGENTS.md) first: it is the single source of truth for
architecture, constraints and engineering standards.

## Repository tooling

The repo is a two-language workspace:

- **Python** — a [uv](https://docs.astral.sh/uv/) workspace. Members are
  discovered by glob (`services/*`, `agents/*`, `simulators/*`,
  `packages/py-common`); a new folder with a `pyproject.toml` is picked up
  automatically, no config change. Dev tools (ruff, mypy, pytest) come from
  the root dev dependency-group.
- **TypeScript** — npm workspaces (`infra`, `apps/*`, `packages/ui-kit`,
  `packages/api-clients`). Each workspace defines its own `lint` /
  `typecheck` / `test` scripts.

Prerequisites: Node ≥ 22.20, [uv](https://docs.astral.sh/uv/) with Python
3.13. First-time setup:

```bash
npm install    # root + npm workspaces
uv sync        # Python workspace venv + dev tools
```

### Root commands

All commands run from the repo root. `scripts/workspace-tasks.mjs` discovers
workspaces by scanning for marker files (`pyproject.toml` / `package.json`),
runs **every** workspace (no fail-fast), names each failing workspace and
echoes the failing lines, and exits 1 if any failed.

| Command | What it does |
|---|---|
| `npm run lint` | Per Python workspace: `ruff check .` + `ruff format --check .`. Per TS workspace: its `lint` script. |
| `npm run typecheck` | Per Python workspace: `mypy --strict src`. Per TS workspace: its `typecheck` script. |
| `npm run test` | Per Python workspace: `pytest -q`. Per TS workspace: its `test` script. |
| `npm run check` | The one-command repository gate: `lint` + `typecheck` + `test` across all workspaces. |
| `npm run infra:check` | `check` + `cdk synth` — the compliance gate: region-confinement and required-tags aspects plus cdk-nag must report zero findings. Run before every deploy. |
| `npm run smoke` | Post-deploy smoke test (`scripts/smoke-test.mjs`): reads the health URL from `infra/cdk-outputs.dev.json` (or takes it as the first argument) and polls `GET /health` until HTTP 200 with `status: "ok"` and a non-empty `version`, or timeout. Exit 0 healthy, 1 not healthy, 2 usage/config error. Tunables: `SMOKE_TIMEOUT_S` (default 120), `SMOKE_POLL_INTERVAL_S` (default 5). A URL guard accepts only `https://*.execute-api.us-east-2.amazonaws.com` unless `--allow-url` is passed (local testing only). |

### Additional test suites

Two root-level suites live outside the component workspaces and are run with
their own commands:

```bash
node --test tests/scripts/                                # smoke-script tests (node:test)
uv run --with schemathesis pytest tests/contract -q       # contract test vs contracts/openapi/health.yaml
```

## Where things live

| Path | Contents |
|---|---|
| `infra/` | CDK app — one stack per component group, us-east-2. See [`infra/README.md`](infra/README.md) |
| `services/<component>/` | Python Lambda services. First member: [`services/health`](services/health/README.md) |
| `contracts/` | OpenAPI / AsyncAPI contracts |
| `scripts/` | Workspace task runner and smoke test |
| `docs/runbooks/` | Operational runbooks (e.g. [deploy-dev](docs/runbooks/deploy-dev.md)) |
| `docs/demo/` | Demo scripts per change |
| `openspec/` | Specs and changes (OpenSpec) |
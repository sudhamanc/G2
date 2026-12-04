# Dependency audit notes — add-platform-baseline (task 5.3)

Run by: devops-engineer · Date: 2026-12-04 · Branch: `change/add-platform-baseline`

Per AGENTS.md §8.6 ("Run dependency audits (`npm audit`, `pip-audit`) on every
change") and threat model §3.5 R1. For the test-engineer to fold into
`factory/test-report.md`.

## 1. npm audits (`npm audit --omit=dev`)

| Scope | Command | Result |
|---|---|---|
| Root workspace (lockfile-wide) | `npm audit --omit=dev` | **0 vulnerabilities** (exit 0) |
| `@galaxy/infra` workspace | `npm audit --omit=dev --workspace @galaxy/infra` | **0 vulnerabilities** (exit 0) |

Notes:

- `--omit=dev` per the task text; the root lockfile audit already covers the
  `@galaxy/infra` devDependencies (aws-cdk-lib, cdk-nag, jest, eslint,
  typescript, tsx) because npm workspaces share one lockfile.
- No findings → no remediations and no dispositions needed.

## 2. Python audit (`uvx pip-audit` against the committed `uv.lock`)

`pip-audit` does not read `uv.lock` (TOML) directly, so the committed lock was
exported to a pinned requirements file first (lock stays authoritative):

```sh
uv export --frozen --no-emit-project --no-hashes --all-groups \
  -o /tmp/requirements-audit.txt
uvx pip-audit -r /tmp/requirements-audit.txt
```

- `--frozen` proves the committed `uv.lock` is current; `--all-groups` includes
  the root dev dependency-group (ruff, mypy, pytest, pytest-cov, hypothesis)
  and all transitive packages — 17 pinned packages audited.
- Result: **No known vulnerabilities found** (exit 0).
- Runtime surface is empty today: `services/health` declares no runtime
  dependencies (stdlib only), so the lock surface is exactly the dev toolchain.
  Later changes that add runtime dependencies inherit this audit step — rerun
  the same two commands on every change per AGENTS.md §8.6.

## Disposition summary

| Finding | Disposition |
|---|---|
| (none — both audits clean) | n/a |

No remediation required. Re-run both commands on every change that touches
`package-lock.json` or `uv.lock`.
# Demo: add-platform-baseline — the platform stands up

**Act 1 of the platform-foundations roadmap** (`docs/roadmap/platform-foundations.md`).
~5 minutes. One deploy command brings up the dev environment in us-east-2;
the compliance scan is clean, every resource is tagged, the smoke test hits a
live health endpoint and gets a 200, a re-deploy changes nothing, and one root
command lints, type-checks and tests every workspace.

## Setup (before the demo)

- Valid credentials: `aws sts get-caller-identity --profile aws-toolkit` succeeds
  (if expired: `aws login --profile aws-toolkit`).
- CDKToolkit bootstrapped in us-east-2 (first run only — see
  `docs/runbooks/deploy-dev.md` §1).
- `npm install` and `uv sync` done at the repo root.
- Clean slate: the `Galaxy-dev-Baseline` stack does **not** exist yet
  (`aws cloudformation describe-stacks --stack-name Galaxy-dev-Baseline
  --profile aws-toolkit --region us-east-2` should report it does not exist;
  if it does, `npx cdk destroy Galaxy-dev-Baseline --profile aws-toolkit`
  from `infra/` first).
- Pre-warm the bundle once (`npm run infra:check`) so the demo deploy is not
  slowed by a cold asset build.

## Steps

### 1. The compliance gate — zero findings (0:30)

```bash
npm run infra:check
```

**Expected:** exit 0. Root tooling passes across both workspaces
(`services/health`, `infra`), then `cdk synth` runs the two synth-time
aspects and cdk-nag — **zero findings**. Point at the output: the region
confinement and required-tags guards run *before any resource exists*.

### 2. One deploy command (1:30)

```bash
cd infra
npx cdk deploy Galaxy-dev-Baseline --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

Approve the prompt (the human gate).

**Expected:** CloudFormation creates the stack — API Gateway HTTP API, the
Python 3.13 arm64 Lambda, log groups — and prints
`HealthEndpointUrl` (Outputs section). ~2–3 minutes.

### 3. Every resource is tagged (0:30)

```bash
aws resourcegroupstaggingapi get-resources --profile aws-toolkit \
  --region us-east-2 \
  --tag-filters '[{"Key":"project","Values":["galaxy"]},
                  {"Key":"env","Values":["dev"]},
                  {"Key":"component","Values":["baseline"]}]'
```

**Expected:** every deployed resource comes back — `project=galaxy`,
`env=dev`, `component=baseline`. Tags are not a convention: a missing tag
fails synth (shown by the `RequiredTagsCheck` aspect test in `infra/test/`).

### 4. Smoke test — live 200 (0:45)

```bash
cd ..
npm run smoke
```

**Expected:**

```text
smoke test: polling https://<id>.execute-api.us-east-2.amazonaws.com/health ...
smoke test passed: HTTP 200, status "ok", version "<git-sha>"
```

Exit 0. Note the `version`: the git SHA injected at synth time — the response
proves *which build* is live. The smoke test validates the contract
(`status: "ok"`, non-empty `version`), not just reachability.

### 5. Re-deploy: no changes (0:45)

```bash
cd infra
npx cdk deploy Galaxy-dev-Baseline --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

**Expected:** `There were no changes in the stack Galaxy-dev-Baseline` —
the baseline is stable and idempotent.

### 6. One command builds and tests everything (0:45)

```bash
cd ..
npm run check
```

**Expected:** exit 0 — lint, type-check and tests run across every discovered
workspace (`services/health`: ruff, mypy --strict, pytest; `infra`: eslint,
tsc, jest). New component folders are picked up automatically — no tooling
change — so every later change inherits this.

## Talking points

- **Gates before resources:** region confinement, required tags and cdk-nag
  all run at synth time; a violation fails with a named resource and nothing
  is deployed.
- **Cost-minimal by construction:** the whole environment is per-request
  billed (Lambda, HTTP API, Logs) — ≈ $0 idle, no VPC, no always-on compute.
- **The smoke test is the deploy gate** for this and every future change;
  it reads the deploy outputs, so the pipeline is self-verifying.
- **One-command tooling:** glob-discovered uv + npm workspaces mean the
  hundred-component future builds and tests exactly like this two-workspace
  present.
- **This is Act 1.** Acts 2–4 (shared library, identity, event hub) and the
  order walking skeleton deploy into this baseline.

## Cleanup (after the demo, on human decision)

```bash
cd infra && npx cdk destroy Galaxy-dev-Baseline --profile aws-toolkit
```
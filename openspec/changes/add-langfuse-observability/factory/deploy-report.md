# Deploy report — add-langfuse-observability (task 7.2)

- **Stage:** deploy · **Agent:** devops-engineer · **Date:** 2026-12-11
- **Verdict:** PASS — verification-only deploy stage. This change ships **no CDK**; the only ops action in the entire change was the out-of-band creation of the `galaxy/langfuse` secret (task 1.3). No stacks were created, changed or destroyed.

## 1. CDK impact — no diff, nag-clean

- **Zero files changed under `infra/`**: `git diff --name-only <merge-base 9200ec57>..HEAD -- infra/` is empty. This change adds no CDK diff.
- **Synth + cdk-nag:** `npm run synth --workspace @galaxy/infra` (`cdk synth --quiet`) exits **0** — clean with `cdk-nag` `AwsSolutionsChecks` active (`infra/bin/galaxy.ts` L56). No suppressions added.
- **`npm run infra:check` — known deviation (pre-existing, not a delta regression):** the full gate currently exits **1**, solely because of **6 ruff I001 import-sort errors in `packages/agent-tracing/tests/`** (`test_adk_scope.py`, `test_config.py`, `test_credentials.py`, `test_example_integration.py`, `test_masking.py`, `test_setup.py`). Verified **pre-existing at the merge base**: 5 of the 6 files are byte-identical to `9200ec57`; the sixth (`test_masking.py`) differs only by test functions added at line 160+ (lld-3, 48616e5/5ff3b19) and its import block fails I001 at the merge base too. The fix exists **unmerged** as `d797dce4` on `change/add-project-reporting-and-appointments`; the final code review (factory log entry 33) adjudicated it: *"cherry-pick at next merge; not a delta regression, no board message (already tracked)"*. The CDK portion of the gate (synth + nag) passes; the lint failure is in a Python package outside this change's delta and outside devops write scope. Carried on the go-live checklist (§6.4).

## 2. Preflight (2026-12-11)

- `aws sts get-caller-identity --profile aws-toolkit` → `AccountFullAccessRole`, account `203407759531` — credentials valid.
- All **22 `Galaxy-dev-*` stacks** in us-east-2 healthy: 7 `CREATE_COMPLETE`, 15 `UPDATE_COMPLETE`, none failed.
- `infra/cdk-outputs.dev.json` (gitignored) rebuilt from **live** CloudFormation outputs (the main-checkout copy dated Dec 6 was stale); all smoke URLs below come from live stack outputs.

## 3. Smoke tests — PASS, no regression

`node scripts/smoke-test.mjs` against dev → **exit 0**:

| Probe | Result |
|---|---|
| Health (`Galaxy-dev-Baseline` → `https://8f2fqw6wx6.execute-api.us-east-2.amazonaws.com/health`) | HTTP 200, `status: "ok"`, opaque version `a77be6daffb69d0b` (16-hex, contract-compliant) ✓ |
| event-hub unauthenticated 401 (`/tmf-api/event/v4/hub`) | TMF-shaped 401 (`code=401 reason=MissingToken`) ✓ |
| product-catalog unauthenticated 401 (`/tmf-api/productCatalogManagement/v5/productSpecification`) | TMF-shaped 401 ✓ |
| service-catalog unauthenticated 401 (`/tmf-api/serviceCatalogManagement/v5/serviceSpecification`) | TMF-shaped 401 ✓ |

## 4. Ops actions performed for this change

**The only ops action was the out-of-band secret creation (task 1.3)** — `galaxy/langfuse` in Secrets Manager (us-east-2), per runbook §1. Verified at deploy stage:

- **Tagged** (AGENTS.md §7): `aws secretsmanager describe-secret --secret-id galaxy/langfuse` returns `project=galaxy`, `env=dev`, `component=ai-agents` — matching runbook §1 required tags. `LastChangedDate 2026-12-11T00:25:55-05:00` corresponds to the factory's `tag-resource` fix (board m-0977 → m-0982; RC-LF-RB-1 resolved and verified in-thread, m-1032).
- **Authenticating**: test-report §9.1/§9.2 show live credential resolution from `galaxy/langfuse` with no WARNING and real traces emitted on both halves (python trace `f1c4ed89…`, plugin trace `fc4dbd9b…`).
- **No other AWS mutation** in this change: no `cdk deploy`, no stack change, no secret-value change. CDK does not own the secret string (design › Secrets Manager secret).

## 5. Secret-scan gate (task 4.2) — results for the go-live checklist

From `factory/test-report.md` §9.3 (re-run 2026-12-11, after the m-0984 allowlist decision and the m-0983/m-0985 plugin fixes):

| Half | Traces scanned | Hits | Accepted-risk records | Gate |
|---|---|---|---|---|
| python (product agents) | 2 (trace `f1c4ed89e4463f78294aee5fe85a3203`) | 0 | 4 (publicKey @ `metadata.scope.attributes.public_key`, m-0984 justification) | **CLEAN — exit 0** |
| plugin (factory) | 6 (trace `fc4dbd9b685d576c6db6fb7317914ee3`, complete root `6820117e4a44b343`) | 0 | 0 | **CLEAN — exit 0** |

- The secret key (`sk-lf-`) and fixture AWS keys are **absent from both halves** (hard-fail checks, no accepted path). MASK_PATTERNS pattern-gap check: clean on both halves.
- Repeatable command (test-report §8.3): `AWS_PROFILE=aws-toolkit uv run --package galaxy-agent-tracing python tests/security/secret_scan_gate.py --trace-id <id>`. **Re-run at go-live**; a hit fails the gate and blocks sign-off (TM-LF-02).

## 6. Go-live checklist (gates)

1. **Key rotation — HUMAN, blocking (factory log scope-2, entry 1):** the current Langfuse key pair was chat-shared during scoping and must be treated as exposed (TM-LF-04). **The human must rotate it before go-live** via the five-step procedure in `docs/runbooks/langfuse-secret-rotation.md` §2: (1) create a new key pair in the Langfuse project; (2) `put-secret-value` into `galaxy/langfuse`; (3) **delete the old chat-shared key pair** in the Langfuse project; (4) verify the old pair is rejected with **401** and the new pair returns **200**; (5) record completion in the factory log. Until then, building/testing against the current keys is allowed (proposal Assumptions). Rotation is ops-only — no cache, no deploy, no CDK change; both consumers pick up new keys at next runtime/plugin start.
2. **Secret-scan gate (4.2):** CLEAN on both halves (§5); re-run at go-live.
3. **Accepted-risk record (TM-LF-02 residual):** 4 records — the Langfuse **public** key at `metadata.scope.attributes.public_key` (unmaskable SDK-v5 instrumentation-scope attribute; public identifier, cannot authenticate alone; m-0984 decision, design › Test design hooks › Accepted-risk allowlist).
4. **Known deviation (lint):** cherry-pick `d797dce4` (ruff I001 ×6, `packages/agent-tracing/tests/`) at the next merge — pre-existing at the merge base, adjudicated in factory log entry 33; `npm run infra:check` exits 0 afterwards.
5. **TM-LF-05 forward obligation:** when the first agent stack exists, import the secret by name (`Secret.fromSecretNameV2`) and `grantRead` on the **exact CDK-resolved ARN** (suffix included) to the AgentCore execution role(s) only — never the `galaxy/langfuse-*` wildcard (runbook §3).

## 7. Stacks and endpoints

No stacks created or changed by this change. Existing dev environment (us-east-2, profile `aws-toolkit`), all healthy (§2). Key endpoints from live outputs:

| Stack | Endpoint |
|---|---|
| Galaxy-dev-Baseline | `https://8f2fqw6wx6.execute-api.us-east-2.amazonaws.com/health` |
| Galaxy-dev-EventHub | `https://aewequ8r24.execute-api.us-east-2.amazonaws.com` |
| Galaxy-dev-ProductCatalog | `https://k7ya8kysg5.execute-api.us-east-2.amazonaws.com` |
| Galaxy-dev-ServiceCatalog | `https://qfvmpxvsgj.execute-api.us-east-2.amazonaws.com` |

## 8. Idle-cost assessment

**Zero.** This change adds no AWS resources (no CDK). The existing dev stacks are unchanged serverless/scale-to-zero resources; nothing hourly or idle was introduced.

## 9. Rollback notes

**Nothing to roll back** — no CDK deploy, no stack or resource change. The only mutable state is the secret *value*, which is out of rollback scope by design (rotation is its intended lifecycle, runbook §2). If the secret is ever deleted and recreated, its ARN suffix changes and the TM-LF-05 grant must be refreshed (runbook §3/§4 — loud deploy-time lookup failure, not a silent stale grant).

## 10. Cleanup

Nothing to clean up for this change. The pre-existing dev environment is kept for further changes; when the human decides to tear it down: `npx cdk destroy <stacks> --profile aws-toolkit` (human-approved; AGENTS.md §4.4), then confirm no retained resources (S3 buckets, log groups, DSQL cluster) remain.
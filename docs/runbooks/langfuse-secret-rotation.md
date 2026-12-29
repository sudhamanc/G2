# Runbook: the `galaxy/langfuse` secret — creation, rotation, grants

Operates the single shared Langfuse credential for Galaxy observability:
the Secrets Manager secret `galaxy/langfuse` (us-east-2, profile
`aws-toolkit`). Written for the `add-langfuse-observability` change
(task 7.1); it carries the five-step rotation procedure verbatim from
design › Secrets Manager secret › Rotation (threat-model TM-LF-04) and the
TM-LF-05 exact-ARN grant procedure (design › Secrets Manager secret ›
Grants).

**Who reads it.** Two consumers, both resolving the secret at runtime with
no cache and no deploy dependency:

- `packages/agent-tracing` (`resolve_credentials`, Python) — every product
  agent on AgentCore Runtime;
- `.opencode/plugins/galaxy-factory-tracing` (`credentials.ts`, TypeScript)
  — the factory process, on the developer's `aws-toolkit` profile (no IAM
  change needed; see the plugin README).

**Shape of the secret value** (all three fields required; `baseUrl` must be
HTTPS — validated at resolution, TM-LF-03):

```json
{"publicKey": "pk-lf-…", "secretKey": "sk-lf-…", "baseUrl": "https://us.cloud.langfuse.com"}
```

**Hard rules:**

- The key values **never** enter the repo, CDK code, committed env files,
  logs or trace payloads (AGENTS.md §8.5; threat-model TM-LF-01/02). They
  exist only in Secrets Manager and in the operator's terminal session.
- **CDK must not own the secret string.** Rotation is a
  `put-secret-value` ops action that CDK would fight.
- The secret is human-managed: creation and rotation are human actions
  (the human creates the Langfuse key pairs); devops runs the AWS commands.

## 1. Creation (out-of-band, task 1.3)

The secret is created once, out-of-band, with the current key pair. Run from
anywhere with the `aws-toolkit` profile:

```bash
aws secretsmanager create-secret \
  --name galaxy/langfuse \
  --description "Galaxy Langfuse Cloud key pair (publicKey, secretKey, baseUrl)" \
  --secret-string '{"publicKey":"pk-lf-<PUBLIC_KEY>","secretKey":"sk-lf-<SECRET_KEY>","baseUrl":"https://us.cloud.langfuse.com"}' \
  --tags '[{"Key":"project","Value":"galaxy"},{"Key":"env","Value":"dev"},{"Key":"component","Value":"ai-agents"}]' \
  --profile aws-toolkit --region us-east-2
```

Verify (returns the three fields; the values stay in your terminal):

```bash
aws secretsmanager get-secret-value \
  --secret-id galaxy/langfuse \
  --profile aws-toolkit --region us-east-2 \
  --query 'SecretString' --output text
```

If the secret already exists, `create-secret` fails with
`ResourceExistsException` — that is fine; use §2 to rotate instead.

## 2. Rotation — the five-step go-live procedure (TM-LF-04)

**Why this exact order.** The current key pair was chat-shared during
scoping and must be treated as exposed (threat-model TM-LF-04, factory log
scope-2). **Creating a new key pair without deleting the old one leaves the
chat-exposed keys valid and the exposure persisting silently** — step 3 is
not optional, and step 4 proves it. Rotation is a `put-secret-value` ops
action only: both consumers pick up the new keys at their next runtime /
plugin start. No cache, no deploy, no CDK change.

Do the steps **in order**.

### Step 1 — the human creates a new key pair in the Langfuse project

In the Langfuse project (US region, `https://us.cloud.langfuse.com`):
**Project Settings → API keys → Create new API key pair**. Copy the public
key (`pk-lf-…`) and the secret key (`sk-lf-…`) — the secret key is shown
only once. Do **not** paste them into any chat, issue, commit or log; keep
them in your terminal session for step 2.

### Step 2 — update the secret (`put-secret-value`)

Export the new values into shell variables first (never type them into a
committed file):

```bash
export LF_PK='pk-lf-<NEW_PUBLIC_KEY>'
export LF_SK='sk-lf-<NEW_SECRET_KEY>'

aws secretsmanager put-secret-value \
  --secret-id galaxy/langfuse \
  --secret-string "{\"publicKey\":\"$LF_PK\",\"secretKey\":\"$LF_SK\",\"baseUrl\":\"https://us.cloud.langfuse.com\"}" \
  --profile aws-toolkit --region us-east-2
```

`baseUrl` stays `https://us.cloud.langfuse.com` (fixed by ADR-0016; the
consumers pin this host — TM-LF-03). Then clear the variables:

```bash
unset LF_PK LF_SK
```

### Step 3 — delete the old chat-shared key pair in the Langfuse project

Back in the Langfuse project (**Project Settings → API keys**), **delete the
old key pair** (the one that was shared in chat). Deleting the old pair is
what actually closes the exposure — a new pair existing alongside it does
nothing.

### Step 4 — verify the old keys are rejected (401)

An authenticated API call with the **old** key pair must return **401**.
Set the old values into variables (from the chat history — they are already
exposed; this call proves they no longer work):

```bash
export LF_OLD_PK='pk-lf-<OLD_PUBLIC_KEY>'
export LF_OLD_SK='sk-lf-<OLD_SECRET_KEY>'

curl -s -o /dev/null -w '%{http_code}\n' \
  -u "$LF_OLD_PK:$LF_OLD_SK" \
  https://us.cloud.langfuse.com/api/public/projects
```

**Expect `401`.** Anything else (especially `200`) means the old keys are
still valid — go back to step 3 and delete them again; do not proceed.

Then confirm the **new** pair works (**expect `200`**):

```bash
export LF_PK='pk-lf-<NEW_PUBLIC_KEY>'
export LF_SK='sk-lf-<NEW_SECRET_KEY>'

curl -s -o /dev/null -w '%{http_code}\n' \
  -u "$LF_PK:$LF_SK" \
  https://us.cloud.langfuse.com/api/public/projects

unset LF_OLD_PK LF_OLD_SK LF_PK LF_SK
```

If the new pair returns `401`, the values were swapped or mistyped —
re-run step 2 with the correct pair, then re-check.

### Step 5 — record completion in the factory log

Append one line to
`openspec/changes/archive/2026-12-11-add-langfuse-observability/factory/log.md` recording:
the date, that the five-step rotation completed, that the old keys were
verified rejected with 401, and that the go-live gate (factory log
scope-2) is cleared. The deploy-stage report (task 7.2) lists this gate on
the go-live checklist.

## 3. TM-LF-05 — exact-ARN grant procedure (when the first agent stack exists)

This change ships **no CDK**; the grant is a forward obligation recorded
here (tasks 1.3/7.1, threat-model TM-LF-05). When the first agent stack is
built, the secret is imported **by name** and granted on the **exact
CDK-resolved secret ARN** — never on a hand-written wildcard:

```ts
// in the agent/foundation stack (infra/lib/…), NOT a new secret resource:
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';

const langfuseSecret = secretsmanager.Secret.fromSecretNameV2(
  scope, 'LangfuseSecret', 'galaxy/langfuse',
);
langfuseSecret.grantRead(agentCoreExecutionRole); // AgentCore execution role(s) only
```

Rules:

- **Never** grant on `arn:…:secret:galaxy/langfuse-*`. Secrets Manager
  appends a random 6-character suffix to every secret's ARN at creation, so
  a bare exact ARN would not match either — and the `galaxy/langfuse-*`
  wildcard is broader than needed: it would also grant read on any future
  `galaxy/langfuse-…` secret. `Secret.fromSecretNameV2` resolves the actual
  secret and `grantRead` emits a policy on its **fully resolved ARN
  (suffix included)** — exact, least privilege, stable across deploys.
- Grant `secretsmanager:GetSecretValue` to the **AgentCore execution
  role(s) only** — no other principal, no wildcard principals.
- If the secret is ever **deleted and recreated**, the ARN suffix changes:
  the grant must be refreshed. The symptom is a loud deploy-time lookup
  failure, not a silent stale grant — re-run the deploy after the stack
  resolves the new ARN.
- The developer-profile read for the factory plugin needs **no IAM change**
  (the human already has `aws-toolkit` access) — documented in the plugin
  README, not here.

## 4. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `put-secret-value` → `ResourceNotFoundException` | The secret was never created (§1) | Run §1 first |
| Old keys still return `200` in step 4 | The Langfuse deletion in step 3 did not take effect | Delete the old pair again in the Langfuse project; re-run step 4 |
| New keys return `401` in step 4 | Public/secret keys swapped or mistyped in step 2 | Re-run step 2 with the correct pair; re-check |
| Agent/factory emits no traces after rotation | Expected until the next runtime/plugin start (no cache) — or the secret value is malformed | Trigger a new agent run / restart opencode; check the one value-free WARNING in the local log |
| Agent stack deploy fails resolving the secret ARN | Secret deleted/recreated → new ARN suffix (TM-LF-05) | Re-deploy the stack so it resolves the new ARN; the grant refreshes |
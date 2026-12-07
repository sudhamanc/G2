# Demo: add-langfuse-observability — watching the factory watch itself

**~5 minutes.** Two halves of one observability contract, both landing in the
same Langfuse Cloud US project (`https://us.cloud.langfuse.com`): a **product
agent** answering *"what is the status of order po-1?"* with a full trace, and
a **factory run** whose subagents appear as distinctly named agent
observations. Along the way: secret values never appear in a trace, and an
unreachable observability platform never breaks an agent (fail-open).

The product-side agents are not built yet — the product half is demonstrated
with the **reference adoption example**
(`packages/agent-tracing-example`), a stub order-intake agent adopted with
zero tracing code of its own. That is the point: the adoption contract is
proven before the agents exist.

## Setup (before the demo)

- **Secret prerequisite:** `galaxy/langfuse` exists in Secrets Manager
  (us-east-2) with `{publicKey, secretKey, baseUrl}` — created out-of-band
  (tasks.md 1.3). Values never enter the repo.
- Valid AWS login: `aws sts get-caller-identity --profile aws-toolkit`.
- Langfuse project open in a browser (the human's project; both sources land
  there, distinguished by tags).
- Plugin installed once: `cd .opencode/plugins/galaxy-factory-tracing && npm install`.
- Python workspace synced: `uv sync` from the repo root.

## Steps and expected results

### 1. Product-agent trace (1:30)

Run the reference adoption example against the real Langfuse project:

```bash
uv run python - <<'EOF'
import asyncio
from galaxy_agent_tracing_example.agent import build_handle, answer_order_status

handle = build_handle()  # setup_tracing: creds from galaxy/langfuse, in memory only
events = asyncio.run(
    answer_order_status(
        handle,
        correlation_id="demo-corr-po1",
        user_id="demo-user-1",
        session_id="demo-session-1",
        order_id="po-1",
        model_profile="fast",
        question="what is the status of order po-1?",
    )
)
handle.flush()
print(events[-1].text)
EOF
```

**Expected:** the agent answers `Order po-1 is in_progress.` — unchanged by
tracing. In Langfuse, filter tags `source=product-agent`:

- a trace named **`order-intake:chat`** appears;
- its **trace id is deterministic** — seeded from the correlation id
  (`demo-corr-po1`), so the trace is findable from the Galaxy-side correlation
  id and back;
- **metadata** shows `correlation_id=demo-corr-po1`, `order_id=po-1`,
  `model_profile=fast`; **user** `demo-user-1`; **session** `demo-session-1`
  (multi-turn conversations group under one session);
- the trace **input is the user message only** — not internal call arguments.

*Honest note for the audience:* the example uses a stub runner, so no model
generations/tokens appear; with a real ADK agent the same trace carries
per-generation token usage, cost and latency, and `galaxy-copilot` routing
nests the component agent under it automatically (ADK `sub_agents` spans —
no duplicate dispatch nodes). That is the forward obligation of each future
agent change; the adoption contract is what this demo proves.

### 2. Factory-run trace (1:30)

Any factory run traces itself (plugin auto-discovered; no config). Open the
Langfuse project and filter tags `source=factory`,
`change=add-langfuse-observability`:

- one trace per **stage segment**, named `factory-stage:<change>:<stage>`,
  tagged `change=` / `stage=` / `environment=`;
- inside it, each dispatched subagent is a **distinctly named agent
  observation** — `backend-developer`, `test-engineer`, … (repeat dispatches
  get `#2`, `#3`) — with its tool calls and model calls nested underneath;
- the trace id is deterministic from `galaxy-factory:<change>:<stage>` —
  **findable from a factory-log entry** for that stage (filtering by the
  change tag shows all stages of a change together).

### 3. No secret value anywhere (0:30)

Open any observation that carried a credential reference (e.g. a tool call
that resolved a secret): it renders as the **placeholder name only** —
`[secret:NAME]` — never the value. The export-stage mask applies the shared
10-pattern list (Langfuse keys, AWS key ids, bearer tokens, keyword-embedded
secrets, connection-string credentials, PEM blocks, bare tokens, optional
PII) to every string attribute, and is **fail-closed**: a masking error drops
the batch rather than leak it. The mandatory secret-scan build gate
(tasks.md 4.2) scans fetched traces for known secret values; a hit blocks
sign-off.

### 4. Fail-open: unreachable platform (0:30)

Point the foundation at an unreachable host — with the matching `allowed_hosts`
constructor override (host pinning means a bare unreachable host would fail
resolution, by design):

```python
from galaxy_agent_tracing import TracingConfig, setup_tracing
handle = setup_tracing(TracingConfig(
    allowed_hosts=("unreachable.invalid",),  # test seam, never an env var
))
```

**Expected:** the agent **still answers normally** — the export failure is
logged locally (SDK logger), nothing retries, nothing blocks. Same on the
factory side: a plugin failure can never surface as a stage failure.

### 5. Close: the only go-live gate (0:30)

The Langfuse key pair used during scoping was shared in chat. **Go-live is
gated on the human rotating it** — five-step procedure (devops runbook,
tasks.md 7.1): create a new key pair → update the secret
(`put-secret-value`) → **delete the old chat-shared pair** → verify the old
keys are rejected (401) → record in the factory log. Rotation is a secret
update only: no deploy, no cache, both sides pick up the new keys at next
start.

## Talking points

- **One contract, two implementations** (ADR-0017): the Python foundation for
  ADK agents and the TypeScript opencode plugin for the factory share one
  secret, one Langfuse project, one tag scheme and one masking pattern list —
  mirrored verbatim, cited by both READMEs.
- **Zero per-agent tracing code:** an agent becomes observable by adopting
  `setup_tracing` + `run_agent`; the reference example proves it (no
  tracing-specific code in the example).
- **Correlation end to end:** the trace id is seeded from the request's
  `X-Correlation-Id` (product) / change+stage (factory) — deterministic and
  recomputable, linking Langfuse traces to CloudWatch/X-Ray ids and factory
  log entries.
- **Secrets discipline:** credentials resolve at runtime from Secrets
  Manager, in memory only, host-pinned; traces carry placeholders only;
  masking is fail-closed; a secret-scan gate blocks sign-off on any hit.
- **Fail-open everywhere:** tracing is best-effort by design — outages
  degrade observability, never agent or factory availability.
- **Cost ≈ $0:** no new AWS compute — one secret entry; the plugin runs
  inside the developer's opencode process; Langfuse Cloud is billed to the
  human's account.
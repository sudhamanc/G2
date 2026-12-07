# galaxy-agent-tracing

Shared tracing foundation for Galaxy agents (ADR-0017, change
`add-langfuse-observability`). One `setup_tracing` call at agent startup, one
`run_agent` entry point per request, **zero per-agent tracing code**.

Credentials resolve at runtime from the `galaxy/langfuse` Secrets Manager
secret (in memory only, never in env/config/logs); tracing **fails open**
(every failure path degrades to untraced + one local WARNING); masking is
**fail-closed** (a masking error drops the export batch, never leaks).

## Adoption contract (for every agent)

1. **Startup** — call `setup_tracing()` once (agent app wrapper):

   ```python
   from galaxy_agent_tracing import TracingConfig, setup_tracing

   handle = setup_tracing(TracingConfig.from_env())
   ```

2. **Per request** — `run_agent` is the **only sanctioned ADK entry point**;
   it wraps `runner.run_async(user_id=..., session_id=...)` (the sync
   `runner.run()` runs on a background thread and loses OTel context):

   ```python
   from galaxy_agent_tracing import AgentRequestContext, run_agent

   request = AgentRequestContext(
       agent_name="order-intake",
       operation="chat",
       correlation_id=correlation_id,   # X-Correlation-Id → deterministic trace id
       user_id=cognito_sub,             # Cognito sub claim
       session_id=adk_session_id,       # conversation grouping
       order_id=order_id,               # optional
       model_profile=profile_name,      # resolved profile NAME, never a model id
       user_input=user_text,            # the user's request → trace input
   )
   async for event in run_agent(handle, request, runner, new_message):
       ...
   ```

3. **Sync-runner guard** — one line per agent change (rejects hand-rolled
   sync runners that would silently lose OTel context):

   ```python
   from galaxy_agent_tracing.testing import find_sync_runner_calls

   assert find_sync_runner_calls((src / "app.py").read_text()) == []
   ```

   (or scan the whole agent package the same way).

### `AgentRequestContext` fields

| Field | Meaning |
|---|---|
| `agent_name` | e.g. `order-intake`, `galaxy-copilot` |
| `operation` | e.g. `chat`, `status-report` |
| `correlation_id` | the request's `X-Correlation-Id`; seeds the deterministic trace id |
| `user_id` | Cognito `sub` claim of the acting user |
| `session_id` | ADK session id (multi-turn grouping) |
| `order_id` | optional; rides as trace metadata |
| `model_profile` | resolved model-profile **name** (never a provider/model id); rides as trace + generation metadata |
| `user_input` | the user's request text → trace input |

### Disable switches and env vars (non-secret only)

| Env var | Effect |
|---|---|
| `GALAXY_TRACING_ENABLED=false` / `0` | tracing off; agents run normally, emit nothing |
| `GALAXY_TRACING_SECRET_ID` | secret name (default `galaxy/langfuse`) |
| `GALAXY_TRACING_ENV` | `dev` (default) or `demo` → `langfuse.environment` + `environment=` tag |
| `GALAXY_TRACING_SAMPLE_RATE` | 0.0–1.0 (default 1.0) |

`TracingConfig.allowed_hosts` (baseUrl host pinning, TM-LF-03) is settable
**only via the constructor seam, never via env**.

### Masking

Export-stage masking (`mask_otel_spans` hook) applies the shared pattern list
1–10 (Langfuse keys, AWS key ids, bearer tokens, keyword-embedded
`key=value` secrets, connection-string credentials, PEM private keys, bare
40-char tokens, optional email/phone PII) to every string attribute;
`[secret:NAME]` placeholders pass through; correlation/order/user ids are
never masked. The pattern list is the **single shared artifact** mirrored
verbatim in the factory plugin's `masking.ts` and cited by both READMEs
(completed by task 6.1).

> Full adoption docs (demo story, rotation, self-audit) land with task 6.1.

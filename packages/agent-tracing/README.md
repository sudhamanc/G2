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
       correlation_id=correlation_id,  # X-Correlation-Id → deterministic trace id
       user_id=cognito_sub,  # Cognito sub claim
       session_id=adk_session_id,  # conversation grouping
       order_id=order_id,  # optional
       model_profile=profile_name,  # resolved profile NAME, never a model id
       user_input=user_text,  # the user's request → trace input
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

A complete, runnable adoption lives in
[`packages/agent-tracing-example`](../agent-tracing-example/README.md) — a
minimal stub order-intake agent with **no tracing code of its own**; it is
also the demo's "product agent answers an order status question" trace.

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
**only via the constructor seam, never via env** — an env knob would re-open
the redirect hole a compromised secret would create.

## Masking — the shared pattern list (single artifact)

Export-stage masking (`mask_otel_spans` hook) applies the pattern list below,
**in order**, to every string attribute of every span. `langfuse.*.metadata.*`
keys are JSON-decoded, masked recursively and re-encoded. Values already in
`[secret:NAME]` placeholder form pass through. Order ids, correlation ids and
user ids are **never** masked (they are the correlation contract and are not
secret).

This list is the **single shared artifact**: it is mirrored verbatim in the
factory plugin's [`.opencode/plugins/galaxy-factory-tracing/masking.ts`](../../.opencode/plugins/galaxy-factory-tracing/masking.ts)
(JS-syntax equivalents; the plugin applies patterns 9–10 unconditionally —
the Python side gates them behind `mask_pii`, default `true`, so the effective
behavior matches) and cited by both READMEs. Changing it means changing both
sides in the same commit.

| # | Pattern (name) | Matches | Replacement |
|---|---|---|---|
| 1 | `langfuse-public-key` | `pk-lf-…` Langfuse public keys | `[REDACTED LANGFUSE PUBLIC KEY]` |
| 2 | `langfuse-secret-key` | `sk-lf-…` Langfuse secret keys | `[REDACTED LANGFUSE SECRET KEY]` |
| 3 | `aws-access-key-id` | `AKIA…` / `ASIA…` AWS access key ids | `[REDACTED AWS ACCESS KEY ID]` |
| 4 | `bearer-token` | `Bearer <token>` | `Bearer [REDACTED]` |
| 5 | `keyword-secret-value` | keyword-embedded `key=value` secrets — the keyword may carry word characters before and after it (`password`, `secret`, `token`, `api_key`, `client_secret`, `access_key`, `credential`, `private_key`, …), so `"SecretString": "…"`, `AWS_SECRET_ACCESS_KEY=…` and `client_secret: …` all match | key kept, value `[REDACTED]` |
| 6 | `connection-string-credential` | the password in `scheme://user:pass@host` (postgres, mysql, amqp, https, …) | `\1[REDACTED]\2` |
| 7 | `pem-private-key` | `-----BEGIN … PRIVATE KEY-----` blocks | `[REDACTED PRIVATE KEY]` |
| 8 | `bare-secret-token` | bare 40-char base64-alphabet tokens (AWS secret access key shape); **skipped** for strings containing `://` (connection strings are pattern 6's job) | `[REDACTED]` |
| 9 | `email` (`mask_pii` only) | email addresses | `[REDACTED EMAIL]` |
| 10 | `phone` (`mask_pii` only) | phone numbers | `[REDACTED PHONE]` |

**Fail-closed (TM-LF-01):** `galaxy_mask_otel_spans` has deliberately no
try/except — an internal error **raises**, and the Langfuse SDK then drops the
whole export batch. Losing observability is acceptable; leaking is not. The
agent is unaffected either way.

## Run and test locally

```bash
uv sync                                  # from the repo root (workspace member)
uv run pytest packages/agent-tracing -q  # 80+ unit + integration tests, no network
uv run ruff check packages/agent-tracing
uv run mypy --strict packages/agent-tracing/src
```

The example's end-to-end integration test
(`packages/agent-tracing/tests/test_example_integration.py`) runs the
reference agent through the real `setup_tracing` path with a moto secret and a
fake export — no network, no credentials.

## Links

- Spec: `openspec/changes/archive/2026-12-11-add-langfuse-observability/specs/ai-agents/spec.md`
  (observability requirements; the `factory-observability` capability covers
  the plugin side)
- Design: `openspec/changes/archive/2026-12-11-add-langfuse-observability/design.md` (§ Shared
  contract, § packages/agent-tracing, § Masking)
- ADRs: 0016 (Langfuse as the agent observability platform), 0017 (dedicated
  package, not `py-common`)
- Factory plugin README:
  [`.opencode/plugins/galaxy-factory-tracing/README.md`](../../.opencode/plugins/galaxy-factory-tracing/README.md)
- Demo: [`docs/demo/add-langfuse-observability.md`](../../docs/demo/add-langfuse-observability.md)
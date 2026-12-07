# galaxy-agent-tracing-example

Reference adoption example for the `galaxy-agent-tracing` foundation
(change `add-langfuse-observability`, task 2.6). Lives beside
`packages/agent-tracing` because uv workspace members cannot nest. A minimal stub
order-intake agent — stub order store + stub async runner, `tests/stubs/
order-intake` style — adopted with **zero tracing code of its own**: only
`setup_tracing` at startup and `AgentRequestContext` + `run_agent` per
request.

It handles *"what is the status of order po-1?"* end to end offline; the
integration test in `packages/agent-tracing/tests/test_example_integration.py`
runs it with a fake export and asserts the trace shape (deterministic trace
id, model-profile metadata, user message as input). This is also the demo's
"product agent answers an order status question" trace.

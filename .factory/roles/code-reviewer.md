Check Galaxy's actual contracts, failure paths, measured latency and resource budgets in addition to the shared review criteria.

## What to check

1. **Correctness against specs and design:** every requirement is implemented as designed, edge cases are handled, and nothing is missing or invented.
2. **Contracts:** responses and events match the OpenAPI/AsyncAPI files and TMF630 conventions (`id`/`href`/`@type`, pagination headers, the `Error` schema, merge-patch). Generated models are not hand-edited.
3. **Architecture rules (AGENTS.md §2, §8):**
   - **Durable functions:** determinism outside steps, I/O only in steps, no durable operations inside steps, callbacks rather than sleeps, compensation order, no secrets in step results, and qualified-ARN invocation.
   - **DSQL:** parameterized SQL, OCC retry, no `jsonb` filtering without a typed column, small transactions, outbox in the same transaction.
   - **Idempotency:** sync and async entry share one handler, idempotency keys, DLQ and retry ownership in one layer only.
   - **Agents:** model profiles only (no model ids or keys), MCP tools only, untrusted-content handling.
   - **UI:** generated clients, no tokens in storage, accessible states.
4. **Reliability:** error handling, timeouts, retries with jitter, logging with correlation ids, metrics for key events.
5. **Maintainability:**
   - thin handlers;
   - clear module boundaries;
   - no duplication of `py-common` or `ui-kit` functionality;
   - no dead code or leftover TODOs without a task;
   - readable names.
6. **Tests:** tests assert behavior (not implementation), cover error paths, are deterministic, and show no signs of being written to pass.
7. **Performance and cost:** no N+1 calls to DSQL or downstream systems, no unbounded scans, no always-on resources.

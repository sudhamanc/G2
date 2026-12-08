"""The model-registry Lambda entry point — a single path-dispatching router
(design §9 — task 4.1).

The model-registry stack (``infra/lib/model-registry-stack.ts``) wires the
sixteen contract routes of ``galaxy-dev-model-registry`` under the single base
path ``/tmf-api/modelRegistryManagement/v1`` to **one** Lambda whose entry
point is ``model_registry.router.handler``. This module dispatches by base
path then resource + segments, to the per-route ``tmf_handler`` handlers; each
per-route handler then does its own full ``tmf_handler`` processing
(correlation, parsing, authentication, authorization, idempotency).

**Correlation boundary (m-0139 lesson):** ``X-Correlation-Id`` is **not**
bounded or rejected here — the delivered ``resolve_correlation_id``
**substitutes** a fresh id for a malformed value (never echoes the raw one),
so the contract deliberately declares no ``maxLength`` on the header.

Authentication is **not** done here: it is required-by-default in every
per-route ``tmf_handler`` (TM-02), so a known route always authenticates
before any work; only a route that matches nothing is answered directly
(404 — it addresses no protected data).
"""

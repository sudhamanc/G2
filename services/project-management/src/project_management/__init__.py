"""project-management — the customer-project core component (add-project-management-core).

Two plain event-driven Lambdas (design D11 — no durable executions):

- :mod:`project_management.router` — the API entry (``router.handler``): the
  16 TMF630-conformant operations under ``/tmf-api/projectManagement/v5``
  (``customerProject`` + the ``projectSite`` / ``milestone`` read-only
  sub-resources and the ``raItem`` / ``projectTask`` managed ones). The #7
  boundary is hard: **no appointment (TMF646) and no exportable-report
  resource ships** — exactly the 16 contracted operations.
- :mod:`project_management.consumer` — the SQS event-source entry
  (``consumer.handler``): the event-fed projection (events are triggers, not
  data sources — the current order is read back over M2M, ADR-0015), the
  per-site / milestone roll-ups and the jeopardy forward seam (inert until
  orchestration skeleton #6 publishes a real producer).

Five ``galaxy.project-management.*`` events go through the transactional
outbox (:mod:`project_management.events`), published post-commit with the
dedicated M2M client (:mod:`project_management.m2m`).
"""

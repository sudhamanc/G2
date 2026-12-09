"""product_catalog — the Galaxy TMF620 product-catalog component.

Versioned product specifications (TMF620 v5) with an enforced lifecycle
(``draft → test → active → retired``), typed characteristic definitions,
service-specification links and transactional-outbox state-change events.

The component is a single Lambda dispatched by :mod:`product_catalog.router`
(the stack wires ``product_catalog.router.handler``). It consumes the delivered
``galaxy_common`` library (handler factory, TMF models, DSQL access, outbox,
idempotency, fail-closed Cedar authorization) as-is — no platform machinery is
reimplemented here (design › D10).

Module layout (design › Handlers):

- :mod:`product_catalog.config` — typed, fail-fast environment configuration.
- :mod:`product_catalog.deps` — injectable dependency seams (DSQL, VP, secrets,
  publisher) so the whole component unit-tests with no AWS.
- :mod:`product_catalog.domain` — pure lifecycle state machine, version
  numbering, characteristic/link validation and the merge-patch allowlist.
- :mod:`product_catalog.repository` — parameterized SQL work functions for
  ``galaxy_common.db.transaction``.
- :mod:`product_catalog.specifications` — the resource handlers (list/create/
  item/serviceLink).
- :mod:`product_catalog.events` — EventSpec construction and the outbox →
  publish ordering.
- :mod:`product_catalog.m2m` — the dedicated M2M token provider (ADR-0003).
- :mod:`product_catalog.router` — the Lambda entry point (path dispatch).
"""

from __future__ import annotations

__all__: list[str] = []

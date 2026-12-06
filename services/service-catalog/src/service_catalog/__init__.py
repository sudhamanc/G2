"""service_catalog — the Galaxy TMF633 service-catalog component.

Service specifications (CFS/RFS) with an enforced lifecycle, versioned
decomposition rules, versioned fulfillment patterns with dry run, deterministic
decomposition evaluation and transactional-outbox state-change events.

A single Lambda dispatched by :mod:`service_catalog.router` (``handler``).

Module layout (design › Handlers):

- ``config`` typed env configuration; ``deps`` injectable seams;
- ``router`` Lambda entry point (dispatch, auth, error model);
- ``specs`` / ``patterns`` / ``rules`` / ``evaluation`` domain services;
- ``repository`` parameterized SQL work functions and the OCC unit of work;
- ``events`` outbox + post-commit publish; ``m2m`` M2M token provider;
- ``product_catalog_client`` upstream product-spec lookup;
- ``known_systems`` known-system registry seam.
"""

from __future__ import annotations

__all__: list[str] = []

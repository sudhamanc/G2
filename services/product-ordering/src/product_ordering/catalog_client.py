"""Catalog reads for acceptance validation (design §4, D4/ADR-0009).

``GET {GALAXY_CATALOG_API_URL}/productSpecification/{id}`` with the component's
own M2M token (one client, two audiences: hub publish + catalog reads). Per-
warm-environment TTL cache keyed by version id (60 s; negative results never
cached), connect 2 s / read 5 s, no in-path retries. Connection error, timeout,
5xx or an own-token 401/403 → ``503 CatalogUnavailable`` (nothing stored); a
catalog **404** is not an outage — the referenced version does not exist → 400.

(Implemented in task 4.1.)
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

__all__ = ["CatalogClient", "ProductSpecVersion"]


@dataclass(frozen=True)
class ProductSpecVersion:
    """What the acceptance validation needs from a product specification version."""

    id: str
    version: str
    lifecycle_status: str
    characteristics: tuple[dict[str, Any], ...] = ()


class CatalogClient:
    """The bounded catalog read client (skeleton — implemented in task 4.1)."""

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Callable[[], str] | None = None,
    ) -> None:
        self._base_url = base_url
        self._token_provider = token_provider

    def get_version(self, version_id: str) -> ProductSpecVersion:
        raise NotImplementedError("task 4.1")

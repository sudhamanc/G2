"""Package smoke test: the package imports and exposes its module layout."""

from __future__ import annotations

import importlib

import pytest

MODULES = [
    "cancellation",
    "config",
    "consumer",
    "decomposition",
    "deps",
    "domain",
    "events",
    "m2m",
    "orders",
    "product_order_client",
    "repository",
    "reports",
    "router",
    "service_catalog_client",
]


@pytest.mark.parametrize("module", MODULES)
def test_module_imports(module: str) -> None:
    importlib.import_module(f"service_ordering.{module}")


def test_api_base_path() -> None:
    from service_ordering.config import API_BASE_PATH

    assert API_BASE_PATH == "/tmf-api/serviceOrderingManagement/v5"

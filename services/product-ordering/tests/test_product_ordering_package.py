"""Package smoke test: the package imports and exposes its module layout."""

from __future__ import annotations

import importlib

import pytest

MODULES = [
    "accept",
    "cancellation",
    "catalog_client",
    "config",
    "consumer",
    "deps",
    "domain",
    "events",
    "m2m",
    "orders",
    "relationships",
    "repository",
    "reports",
    "router",
]


@pytest.mark.parametrize("module", MODULES)
def test_module_imports(module: str) -> None:
    importlib.import_module(f"product_ordering.{module}")


def test_api_base_path() -> None:
    from product_ordering.config import API_BASE_PATH

    assert API_BASE_PATH == "/tmf-api/productOrderingManagement/v5"

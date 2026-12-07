"""Skeleton smoke test: the package imports cleanly (task 1.2)."""

import importlib

import product_catalog


def test_package_imports() -> None:
    assert product_catalog.__doc__ is not None
    assert "product-catalog" in product_catalog.__doc__


def test_design_modules_exist() -> None:
    """The design's module skeleton (design › Handlers — module layout)."""
    for module in (
        "product_catalog.config",
        "product_catalog.deps",
        "product_catalog.router",
        "product_catalog.specifications",
        "product_catalog.domain",
        "product_catalog.repository",
        "product_catalog.events",
        "product_catalog.m2m",
    ):
        importlib.import_module(module)

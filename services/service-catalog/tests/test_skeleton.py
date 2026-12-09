"""Skeleton smoke test: every module of the design's layout imports."""

from __future__ import annotations

import importlib

import pytest

MODULES = [
    "config",
    "deps",
    "router",
    "specs",
    "rules",
    "patterns",
    "evaluation",
    "repository",
    "events",
    "m2m",
    "product_catalog_client",
    "known_systems",
]


@pytest.mark.parametrize("name", MODULES)
def test_module_imports(name: str) -> None:
    assert importlib.import_module(f"service_catalog.{name}")

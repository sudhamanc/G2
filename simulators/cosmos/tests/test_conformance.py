"""The shared conformance suite runs with the Cosmos profile (design §4
parity tests — task 6.3): one suite, two voices — a shell that diverges
fails."""

from __future__ import annotations

import importlib.util
import pathlib
from typing import Any

import pytest

from cosmos_simulator.profile import COSMO_PROFILE

_CONFORMANCE = (
    pathlib.Path(__file__).resolve().parents[3]
    / "packages"
    / "fulfillment-core"
    / "tests"
    / "conformance.py"
)


def _load_conformance() -> Any:
    spec = importlib.util.spec_from_file_location(
        "fulfillment_conformance", _CONFORMANCE
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_TESTS = _load_conformance().run_conformance(COSMO_PROFILE)


@pytest.mark.parametrize("name,fn", _TESTS, ids=[name for name, _ in _TESTS])
def test_conformance(name: str, fn: Any) -> None:
    fn()

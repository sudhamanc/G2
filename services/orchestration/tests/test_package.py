"""Package smoke test: the skeleton imports and the durable SDK pin resolves.

Proves the uv workspace member installs, the Lambda Durable Functions SDK
pin (``aws-durable-execution-sdk-python>=3.1,<3.2``, resolved current at
scaffold time — task 1.2) is importable, and every module of the design ›
Handlers layout is present.
"""

from __future__ import annotations

from importlib import import_module, metadata

import pytest

MODULES = [
    "catalog_client",
    "commands",
    "config",
    "coordinator",
    "deps",
    "domain",
    "events",
    "hub_client",
    "item_execution",
    "m2m",
    "plan_builder",
    "reads",
    "repository",
    "router",
    "sweeper",
    "upstream_client",
]


@pytest.mark.parametrize("name", MODULES)
def test_every_handler_module_is_importable_with_a_design_docstring(
    name: str,
) -> None:
    module = import_module(f"orchestration.{name}")
    assert module.__doc__, f"orchestration.{name} has no docstring"


def test_durable_sdk_pin_resolves() -> None:
    # The pin is resolved from the AWS Durable Execution SDK docs + PyPI at
    # scaffold time (task 1.2, AGENTS.md §8.9): 3.1.0 was current. The
    # decorator and context types the plan-item execution builds on must be
    # importable from the installed version.
    from aws_durable_execution_sdk_python import (
        DurableContext,  # noqa: F401
        durable_execution,  # noqa: F401
        durable_step,  # noqa: F401
    )
    from aws_durable_execution_sdk_python.config import Duration  # noqa: F401

    version = metadata.version("aws-durable-execution-sdk-python")
    major, minor, _patch = (int(part) for part in version.split(".")[:3])
    assert (major, minor) >= (3, 1), f"SDK {version} below the resolved pin"
    assert (major, minor) < (3, 2), f"SDK {version} outside the pinned minor"

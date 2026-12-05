"""Skeleton smoke test: the package imports cleanly (task 1.1 of add-event-hub)."""

import event_hub


def test_package_imports() -> None:
    assert event_hub.__doc__ is not None
    assert "event-hub" in event_hub.__doc__


def test_design_modules_exist() -> None:
    """The design's module skeleton (design › Handlers — service layout)."""
    import importlib

    for module in (
        "event_hub.config",
        "event_hub.deps",
        "event_hub.router",
        "event_hub.subscriptions",
        "event_hub.publish",
        "event_hub.provisioning",
        "event_hub.dead_letters",
        "event_hub.sweeper",
        "event_hub.demo.publisher",
        "event_hub.demo.consumer",
    ):
        importlib.import_module(module)

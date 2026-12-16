"""Announce tests (task 5.3 — D7 fail-open): the no-op-without-config path,
publish-error-does-not-fail-message and the per-recipient channel naming."""

from __future__ import annotations

from typing import Any

import pytest

from notifications import announce, deps


class _FakeAppSync:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.published: list[tuple[str, dict[str, Any]]] = []

    def publish(self, channel: str, payload: dict[str, Any]) -> None:
        if self.fail:
            raise RuntimeError("appsync down")
        self.published.append((channel, payload))


def test_channel_naming_per_recipient() -> None:
    """The per-user channel (the structural scoping — one channel per
    recipient)."""
    assert announce.channel_for("pm-1") == "/users/pm-1/notifications"
    assert announce.channel_for("ops-1") == "/users/ops-1/notifications"


def test_no_op_without_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """D7: either config key absent → the publish wrapper is a no-op (a
    missing AppSync deployment can never fail notification creation)."""
    monkeypatch.delenv("GALAXY_APPSYNC_EVENTS_ENDPOINT", raising=False)
    monkeypatch.delenv("GALAXY_APPSYNC_EVENTS_API_KEY_SECRET", raising=False)
    assert announce.build_publisher() is None
    # announce_live with no publisher configured: a silent no-op.
    deps.set_appsync(None)
    announce.announce_live("pm-1", {"id": "n-1", "state": "unread"})  # no raise


def test_publish_error_does_not_fail_message() -> None:
    """D7 fail-open: every publish is wrapped — an error is logged +
    metric'd and NEVER raised."""
    fake = _FakeAppSync(fail=True)
    deps.set_appsync(fake)
    announce.announce_live("pm-1", {"id": "n-1", "state": "unread"})  # no raise
    assert fake.published == []


def test_successful_publish_per_recipient_channel() -> None:
    fake = _FakeAppSync()
    deps.set_appsync(fake)
    announce.announce_live("pm-1", {"id": "n-1", "state": "unread"})
    announce.announce_live("pm-2", {"id": "n-2", "state": "unread"})
    assert [channel for channel, _ in fake.published] == [
        "/users/pm-1/notifications",
        "/users/pm-2/notifications",
    ]
    payload = fake.published[0][1]
    assert payload["notificationId"] == "n-1"


def test_build_publisher_with_both_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "GALAXY_APPSYNC_EVENTS_ENDPOINT", "https://appsync.example.internal"
    )
    monkeypatch.setenv(
        "GALAXY_APPSYNC_EVENTS_API_KEY_SECRET", "galaxy/dev/appsync/events-api-key"
    )
    publisher = announce.build_publisher()
    assert isinstance(publisher, announce.AppSyncEventsPublisher)
    # Only one of the pair present → still a no-op.
    monkeypatch.delenv("GALAXY_APPSYNC_EVENTS_API_KEY_SECRET")
    assert announce.build_publisher() is None

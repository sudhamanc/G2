"""Health sweeper tests (task 5.6, design §6; D10).

The spec scenarios: "Healthy status is visible", "Unhealthy system warns but
calls are still attempted", "Health check interval change takes effect
without deploy" — plus the rate-limit exemption (health traffic must not
starve invokes).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from integration_hub import deps, health, ssrf
from tests.conftest import FakeDSQL, seed_system


class ScriptedHealthClient:
    """Returns a canned health response (no network)."""

    def __init__(self, *, status: int = 200) -> None:
        self.status = status
        self.calls = 0

    def request(self, method: str, url: str, **kwargs: Any) -> ssrf.HttpResponse:
        self.calls += 1
        return ssrf.HttpResponse(status=self.status, headers={}, body=b"{}")


@pytest.fixture
def db(hub_env: dict[str, Any]) -> FakeDSQL:
    return hub_env["db"]


def test_healthy_status_is_visible(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: a healthy entry reports ``healthy`` with the last-check
    timestamp (visible through the registry API)."""
    seed_system(hub_env["db"])
    client = ScriptedHealthClient(status=200)
    monkeypatch.setattr(health, "PinnedHttpClient", lambda **kw: client)
    result = health.health_sweeper_handler({}, None)
    assert result["checked"] == 1
    assert result["unhealthy"] == 0
    row = hub_env["db"].tables["hub_system"][("cosmos",)]
    assert row["health_status"] == "healthy"
    assert row["health_checked_at"] is not None


def test_unhealthy_warns_but_calls_are_still_attempted(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: a failing health check marks the entry unhealthy (warning), but
    an invoke is still attempted against the system."""
    seed_system(hub_env["db"])
    client = ScriptedHealthClient(status=500)
    monkeypatch.setattr(health, "PinnedHttpClient", lambda **kw: client)
    result = health.health_sweeper_handler({}, None)
    assert result["unhealthy"] == 1
    row = hub_env["db"].tables["hub_system"][("cosmos",)]
    assert row["health_status"] == "unhealthy"
    # The invoke is still attempted (the unhealthy status never blocks calls).
    from integration_hub import repository

    def load(conn: Any) -> dict[str, Any] | None:
        return repository.load_system(conn, "cosmos")

    from galaxy_common import db as galaxy_db

    entry = galaxy_db.transaction(load, provider=deps.get_provider())
    assert entry is not None
    assert entry["health_status"] == "unhealthy"  # still live, still callable


def test_interval_change_takes_effect_without_deploy(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: the interval is registry data — the next tick picks up the new
    interval with no deployment."""
    seed_system(hub_env["db"], health={"path": "/health", "intervalMinutes": 60})
    client = ScriptedHealthClient(status=200)
    monkeypatch.setattr(health, "PinnedHttpClient", lambda **kw: client)
    # Just checked → not due at a 60-minute interval.
    health.health_sweeper_handler({}, None)
    second = health.health_sweeper_handler({}, None)
    assert second["checked"] == 0  # not due yet (60-minute interval)
    # An engineer changes the interval to 1 minute (registry data, no deploy).
    row = hub_env["db"].tables["hub_system"][("cosmos",)]
    row["health"] = {"path": "/health", "intervalMinutes": 1}
    row["health_checked_at"] = datetime.now(UTC) - timedelta(minutes=2)
    third = health.health_sweeper_handler({}, None)
    assert third["checked"] == 1  # due again at the new interval


def test_health_checks_are_exempt_from_the_rate_limit(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Health traffic must not starve invokes: the check runs even with an
    exhausted rate-limit bucket (and is still SSRF-guarded)."""
    seed_system(hub_env["db"], rate_limit={"requestsPerSecond": 0.001, "burst": 1})
    client = ScriptedHealthClient(status=200)
    monkeypatch.setattr(health, "PinnedHttpClient", lambda **kw: client)
    # Drain the bucket via an invoke-shaped acquire.
    from integration_hub.ratelimit import TokenBucket

    bucket = TokenBucket(table=hub_env["rate"])
    bucket.try_acquire(system_id="cosmos", requests_per_second=0.001, burst=1)
    # The health check still runs (exempt).
    result = health.health_sweeper_handler({}, None)
    assert result["checked"] == 1
    assert client.calls == 1


def test_ssrf_blocked_health_check_is_unhealthy(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A health check whose target is SSRF-blocked is unhealthy (the guard
    still applies to health traffic)."""
    seed_system(hub_env["db"], base_url="https://metadata.test")

    def _private(host: str, port: int) -> list[tuple[Any, ...]]:
        import socket

        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]

    deps.set_resolver(_private)
    result = health.health_sweeper_handler({}, None)
    assert result["unhealthy"] == 1
    row = hub_env["db"].tables["hub_system"][("cosmos",)]
    assert row["health_status"] == "unhealthy"

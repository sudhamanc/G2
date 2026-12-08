"""Config tests (task 3.2) — the backoff arithmetic bounded by max and the
``confirm_by`` derivations for both meanings."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from billing_bridge.config import (
    RetryConfig,
    parse_duration_seconds,
    retry_config,
)

NOW = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)


# --------------------------------------------------------------------------
# Duration parsing (the stack sets ISO 8601 durations)
# --------------------------------------------------------------------------


def test_parse_iso_durations() -> None:
    assert parse_duration_seconds("PT2S") == 2.0
    assert parse_duration_seconds("PT30S") == 30.0
    assert parse_duration_seconds("PT2M") == 120.0
    assert parse_duration_seconds("PT5M") == 300.0
    assert parse_duration_seconds("PT1H") == 3600.0
    assert parse_duration_seconds("PT1M30S") == 90.0


def test_parse_plain_seconds() -> None:
    assert parse_duration_seconds("45") == 45.0


def test_parse_invalid_duration_raises() -> None:
    for bad in ("", "P", "PT", "abc", "P1Y"):
        try:
            parse_duration_seconds(bad)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for {bad!r}")


# --------------------------------------------------------------------------
# Backoff arithmetic (bounded by max)
# --------------------------------------------------------------------------


def test_backoff_sequence_is_exponential_and_bounded() -> None:
    policy = RetryConfig(
        backoff_initial_s=2.0, backoff_coefficient=2.0, backoff_max_s=10.0
    )
    assert policy.backoff_for(1) == 2.0
    assert policy.backoff_for(2) == 4.0
    assert policy.backoff_for(3) == 8.0
    assert policy.backoff_for(4) == 10.0  # capped
    assert policy.backoff_for(99) == 10.0  # capped
    assert policy.backoff_for(0) == 2.0  # max(0, attempts-1)


def test_retry_config_defaults_match_the_design() -> None:
    policy = retry_config()
    assert policy.max_attempts == 5
    assert policy.backoff_initial_s == 2.0
    assert policy.backoff_coefficient == 2.0
    assert policy.backoff_max_s == 300.0
    assert policy.confirmation_timeout_s == 120.0
    assert policy.dispatch_grace_s == 30.0


def test_retry_config_reads_env(monkeypatch) -> None:
    monkeypatch.setenv("GALAXY_BILLING_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("GALAXY_BILLING_BACKOFF_INITIAL", "PT5S")
    monkeypatch.setenv("GALAXY_BILLING_CONFIRMATION_TIMEOUT", "PT90S")
    policy = retry_config()
    assert policy.max_attempts == 3
    assert policy.backoff_initial_s == 5.0
    assert policy.confirmation_timeout_s == 90.0


# --------------------------------------------------------------------------
# confirm_by derivations (both documented meanings)
# --------------------------------------------------------------------------


def test_confirmation_deadline_for_sent() -> None:
    policy = RetryConfig(confirmation_timeout_s=120.0)
    assert policy.confirmation_deadline(NOW) == NOW + timedelta(seconds=120)


def test_dispatch_retry_time_for_accepted() -> None:
    policy = RetryConfig(
        backoff_initial_s=2.0, backoff_coefficient=2.0, backoff_max_s=300.0
    )
    assert policy.dispatch_retry_time(NOW, 1) == NOW + timedelta(seconds=2)
    assert policy.dispatch_retry_time(NOW, 3) == NOW + timedelta(seconds=8)
    assert policy.dispatch_retry_time(NOW, 99) == NOW + timedelta(seconds=300)

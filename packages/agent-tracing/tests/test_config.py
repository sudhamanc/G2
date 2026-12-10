"""Task 2.1 tests: TracingConfig.from_env (non-secret env only, TM-LF-03 seam)."""

import logging

import pytest

from galaxy_agent_tracing.config import TracingConfig

ENV_KEYS = (
    "GALAXY_TRACING_ENABLED",
    "GALAXY_TRACING_SECRET_ID",
    "GALAXY_TRACING_ENV",
    "GALAXY_TRACING_SAMPLE_RATE",
    "GALAXY_TRACING_ALLOWED_HOSTS",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_defaults() -> None:
    config = TracingConfig.from_env()
    assert config.enabled is True
    assert config.secret_id == "galaxy/langfuse"
    assert config.region == "us-east-2"
    assert config.environment == "dev"
    assert config.sample_rate == 1.0
    assert config.mask_pii is True
    assert config.flush_on_request is False
    assert config.allowed_hosts == ("us.cloud.langfuse.com",)


@pytest.mark.parametrize("raw", ["false", "FALSE", "0", " false "])
def test_enabled_false_values(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("GALAXY_TRACING_ENABLED", raw)
    assert TracingConfig.from_env().enabled is False


@pytest.mark.parametrize("raw", ["true", "1", "yes"])
def test_enabled_other_values_stay_enabled(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("GALAXY_TRACING_ENABLED", raw)
    assert TracingConfig.from_env().enabled is True


def test_env_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GALAXY_TRACING_SECRET_ID", "galaxy/dev/langfuse")
    monkeypatch.setenv("GALAXY_TRACING_ENV", "demo")
    monkeypatch.setenv("GALAXY_TRACING_SAMPLE_RATE", "0.25")
    config = TracingConfig.from_env()
    assert config.secret_id == "galaxy/dev/langfuse"
    assert config.environment == "demo"
    assert config.sample_rate == 0.25


def test_invalid_sample_rate_falls_back_with_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("GALAXY_TRACING_SAMPLE_RATE", "not-a-number")
    with caplog.at_level(logging.WARNING, logger="galaxy_agent_tracing.config"):
        config = TracingConfig.from_env()
    assert config.sample_rate == 1.0
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_allowed_hosts_is_never_env_readable(monkeypatch: pytest.MonkeyPatch) -> None:
    # TM-LF-03: an env knob would re-open the baseUrl redirect hole.
    monkeypatch.setenv("GALAXY_TRACING_ALLOWED_HOSTS", "evil.example.com")
    config = TracingConfig.from_env()
    assert config.allowed_hosts == ("us.cloud.langfuse.com",)


def test_constructor_overrides_win() -> None:
    config = TracingConfig.from_env(enabled=False, environment="demo")
    assert config.enabled is False
    assert config.environment == "demo"
    assert config.allowed_hosts == ("us.cloud.langfuse.com",)


def test_unknown_override_keys_ignored() -> None:
    config = TracingConfig.from_env(not_a_field="x")
    assert config == TracingConfig()

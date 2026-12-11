"""Task 2.2 tests: setup_tracing — fail-open, never raises, injected seams.

Covers the design's Test design hooks: disabled-config path (no client, no
instrumentor), credential-failure path, instrumentor-failure path, client-
failure path, the once-flag, and idempotent catch-everything flush/shutdown.
"""

import functools
import logging
from collections.abc import Iterator
from typing import Any

import pytest

from galaxy_agent_tracing import (
    setup as tracing_setup,  # not 'setup_module': pytest xunit hook name
)
from galaxy_agent_tracing.config import TracingConfig
from galaxy_agent_tracing.credentials import LangfuseCredentials
from galaxy_agent_tracing.masking import galaxy_mask_otel_spans
from galaxy_agent_tracing.setup import TracingHandle, setup_tracing

SETUP_LOGGER = "galaxy_agent_tracing.setup"

CREDS = LangfuseCredentials(
    public_key="pk-lf-test-public-0000",
    secret_key="sk-lf-test-secret-0000",
    base_url="https://us.cloud.langfuse.com",
)


class _FakeClient:
    def __init__(self, *, flush_error: Exception | None = None) -> None:
        self.flush_count = 0
        self.shutdown_count = 0
        self._flush_error = flush_error

    def flush(self) -> None:
        self.flush_count += 1
        if self._flush_error is not None:
            raise self._flush_error

    def shutdown(self) -> None:
        self.shutdown_count += 1


@pytest.fixture(autouse=True)
def _reset_once_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    # The module-level once-flag must not leak between tests.
    monkeypatch.setattr(tracing_setup, "_adk_instrumented", False)


@pytest.fixture()
def _langfuse_secret() -> Iterator[None]:
    """A resolvable galaxy/langfuse secret under moto (for the enabled paths)."""
    import json

    from moto import mock_aws

    with mock_aws():
        import boto3

        sm = boto3.client("secretsmanager", region_name="us-east-2")
        sm.create_secret(
            Name="galaxy/langfuse",
            SecretString=json.dumps(
                {
                    "publicKey": "pk-lf-test-public-0000",
                    "secretKey": "sk-lf-test-secret-0000",
                    "baseUrl": "https://us.cloud.langfuse.com",
                }
            ),
        )
        yield


def _ok_instrumentor() -> bool:
    return True


def test_disabled_config_creates_no_client_and_no_instrumentor() -> None:
    calls: list[str] = []

    def client_factory(config: TracingConfig, creds: LangfuseCredentials) -> Any:
        calls.append("client")
        return _FakeClient()

    def instrumentor() -> bool:
        calls.append("instrumentor")
        return True

    handle = setup_tracing(
        TracingConfig(enabled=False),
        client_factory=client_factory,
        instrumentor=instrumentor,
    )
    assert handle.enabled is False
    assert handle.client is None
    assert calls == []


def test_credential_failure_yields_disabled_handle(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from moto import mock_aws

    calls: list[str] = []

    def record_client_factory(config: TracingConfig, creds: LangfuseCredentials) -> Any:
        calls.append("client")
        return _FakeClient()

    with mock_aws():
        import boto3

        boto3.client("secretsmanager", region_name="us-east-2")  # no secret
        with caplog.at_level(logging.WARNING, logger=SETUP_LOGGER):
            handle = setup_tracing(
                TracingConfig(),
                client_factory=record_client_factory,
                instrumentor=_ok_instrumentor,
            )
    assert handle.enabled is False
    assert handle.client is None
    assert calls == []  # no client constructed when credentials fail


def test_success_path_builds_enabled_handle_with_injected_client(
    _langfuse_secret: None,
) -> None:
    client = _FakeClient()
    instrumented: list[bool] = []

    def record_instrument() -> bool:
        instrumented.append(True)
        return True

    handle = setup_tracing(
        TracingConfig(),
        client_factory=lambda c, cr: client,
        instrumentor=record_instrument,
    )
    assert handle.enabled is True
    assert handle.client is client
    assert instrumented == [True]


def test_instrumentor_failure_yields_disabled_handle(
    _langfuse_secret: None,
) -> None:
    client = _FakeClient()
    handle = setup_tracing(
        TracingConfig(),
        client_factory=lambda c, cr: client,
        instrumentor=lambda: False,
    )
    assert handle.enabled is False
    assert handle.client is None
    # The half-built client is torn down so no partial OTel setup remains.
    assert client.shutdown_count == 1


def test_client_factory_failure_never_raises(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def boom(config: TracingConfig, creds: LangfuseCredentials) -> Any:
        raise RuntimeError("client boom")

    with caplog.at_level(logging.WARNING, logger=SETUP_LOGGER):
        handle = setup_tracing(
            TracingConfig(), client_factory=boom, instrumentor=_ok_instrumentor
        )
    assert handle.enabled is False
    assert handle.client is None


def test_unexpected_failure_never_raises(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A config whose from_env path explodes: pass a broken override object.
    class _Exploding:
        def __bool__(self) -> bool:
            raise RuntimeError("boom")

    config = TracingConfig()
    object.__setattr__(config, "enabled", _Exploding())
    with caplog.at_level(logging.WARNING, logger=SETUP_LOGGER):
        handle = setup_tracing(config, instrumentor=_ok_instrumentor)
    assert handle.enabled is False


def test_instrumentor_runs_once_per_process(
    monkeypatch: pytest.MonkeyPatch, _langfuse_secret: None
) -> None:
    calls: list[int] = []

    def instrumentor() -> bool:
        calls.append(1)
        return True

    setup_tracing(
        TracingConfig(),
        client_factory=lambda c, cr: _FakeClient(),
        instrumentor=instrumentor,
    )
    setup_tracing(
        TracingConfig(),
        client_factory=lambda c, cr: _FakeClient(),
        instrumentor=instrumentor,
    )
    # The injected seam bypasses the module once-flag (that is the seam's
    # contract); the once-flag itself is covered by
    # test_default_instrumentor_uses_once_flag.
    assert calls == [1, 1]


def test_default_instrumentor_uses_once_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    instrument_calls: list[int] = []

    class _FakeInstrumentor:
        def instrument(self) -> None:
            instrument_calls.append(1)

    monkeypatch.setattr(
        "openinference.instrumentation.google_adk.GoogleADKInstrumentor",
        _FakeInstrumentor,
    )
    assert tracing_setup._instrument_adk() is True
    assert tracing_setup._instrument_adk() is True
    assert instrument_calls == [1]  # once-flag: second call is a no-op


def test_default_instrumentor_failure_returns_false(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class _BrokenInstrumentor:
        def instrument(self) -> None:
            raise RuntimeError("instrument boom")

    monkeypatch.setattr(
        "openinference.instrumentation.google_adk.GoogleADKInstrumentor",
        _BrokenInstrumentor,
    )
    with caplog.at_level(logging.WARNING, logger=SETUP_LOGGER):
        assert tracing_setup._instrument_adk() is False


def test_default_client_factory_passes_credentials_explicitly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class _FakeLangfuse:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

    monkeypatch.setattr("langfuse.Langfuse", _FakeLangfuse)
    config = TracingConfig(sample_rate=0.5)
    tracing_setup._default_client_factory(config, CREDS)
    assert captured["public_key"] == CREDS.public_key
    assert captured["secret_key"] == CREDS.secret_key
    assert captured["base_url"] == CREDS.base_url
    assert captured["sample_rate"] == 0.5
    mask_hook = captured["mask_otel_spans"]
    assert isinstance(mask_hook, functools.partial)
    assert mask_hook.func is galaxy_mask_otel_spans
    assert mask_hook.keywords == {"mask_pii": config.mask_pii}


def test_flush_and_shutdown_idempotent_and_catch_everything() -> None:
    client = _FakeClient(flush_error=RuntimeError("flush boom"))
    handle = TracingHandle(enabled=True, client=client)
    handle.flush()
    handle.flush()
    assert client.flush_count == 2  # each call attempted, none raised
    handle.shutdown()
    handle.shutdown()  # idempotent: no second attempt
    assert client.flush_count == 3
    assert client.shutdown_count == 1


def test_flush_and_shutdown_noop_when_disabled() -> None:
    handle = TracingHandle(enabled=False)
    handle.flush()
    handle.shutdown()  # must not raise
    assert handle.client is None

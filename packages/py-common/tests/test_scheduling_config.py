"""Unit tests for the shared scheduling-defaults reader (task 1.2, ADR-0039).

Pins the LLD Configuration contract for ``/galaxy/<env>/platform/scheduling-defaults``:
the closed Pydantic model (camelCase aliases, bounds 1..365 / 0..365,
``extra=forbid``, booleans rejected), the pure parse/fallback helpers with no
ambient clock, the monotonic in-memory TTL cache (≤ 30 s), the failure
behaviour (last-known-good when warm, shipped defaults (14, 0) when cold, with
a warning log and the ``SchedulingConfigFallbacks`` counter) and the
environment-variable configuration.

All against a fake SSM and an injected monotonic clock — deterministic, no
sleeps, no AWS.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from botocore.exceptions import ClientError
from pydantic import ValidationError

from galaxy_common import scheduling_config

PARAM = "/galaxy/test/platform/scheduling-defaults"


class FakeSSM:
    """The SSM Parameter Store fake: scriptable values and failures."""

    def __init__(self) -> None:
        self.parameters: dict[str, str] = {}
        self.fail_with: Exception | None = None
        self.calls: list[str] = []

    def get_parameter(self, *, Name: str) -> dict[str, Any]:
        self.calls.append(Name)
        if self.fail_with is not None:
            raise self.fail_with
        if Name not in self.parameters:
            raise ClientError(
                {"Error": {"Code": "ParameterNotFound", "Message": "missing"}},
                "GetParameter",
            )
        return {"Parameter": {"Value": self.parameters[Name]}}


class Clock:
    """An injectable monotonic clock (the TTL tests advance it)."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _RecordingMetrics:
    """The metric seam (Powertools Metrics is a no-op outside Lambda)."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str, float]] = []

    def add_metric(self, name: str, unit: str, value: float) -> None:
        self.records.append((name, unit, value))

    def count(self, name: str) -> float:
        return sum(value for metric, _unit, value in self.records if metric == name)


@pytest.fixture(autouse=True)
def metrics(monkeypatch: pytest.MonkeyPatch) -> Iterator[_RecordingMetrics]:
    recorder = _RecordingMetrics()
    monkeypatch.setattr(scheduling_config, "_metrics", recorder, raising=False)
    yield recorder


def _json(value: Any) -> str:
    return json.dumps(value)


def _parameter_is_missing() -> ClientError:
    return ClientError(
        {"Error": {"Code": "ParameterNotFound", "Message": "missing"}},
        "GetParameter",
    )


def _defaults(lead_time: int, window: int) -> scheduling_config.SchedulingDefaults:
    return scheduling_config.SchedulingDefaults.model_validate(
        {"defaultLeadTimeDays": lead_time, "atRiskWindowDays": window}
    )


# --------------------------------------------------------------------------
# The closed model
# --------------------------------------------------------------------------


def test_scheduling_defaults__model__valid_json_parses_both_fields() -> None:
    model = scheduling_config.SchedulingDefaults.model_validate_json(
        _json({"defaultLeadTimeDays": 21, "atRiskWindowDays": 10})
    )
    assert model.default_lead_time_days == 21
    assert model.at_risk_window_days == 10


@pytest.mark.parametrize(
    ("lead_time", "window"),
    [(1, 0), (365, 365)],
)
def test_scheduling_defaults__model__accepts_inclusive_bounds(
    lead_time: int, window: int
) -> None:
    model = scheduling_config.SchedulingDefaults.model_validate_json(
        _json({"defaultLeadTimeDays": lead_time, "atRiskWindowDays": window})
    )
    assert model.default_lead_time_days == lead_time
    assert model.at_risk_window_days == window


@pytest.mark.parametrize(
    "payload",
    [
        {"defaultLeadTimeDays": 0, "atRiskWindowDays": 0},
        {"defaultLeadTimeDays": 366, "atRiskWindowDays": 0},
        {"defaultLeadTimeDays": -1, "atRiskWindowDays": 0},
        {"defaultLeadTimeDays": 14, "atRiskWindowDays": -1},
        {"defaultLeadTimeDays": 14, "atRiskWindowDays": 366},
    ],
)
def test_scheduling_defaults__model__rejects_out_of_range_values(
    payload: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        scheduling_config.SchedulingDefaults.model_validate(payload)


@pytest.mark.parametrize(
    "payload",
    [
        {"defaultLeadTimeDays": True, "atRiskWindowDays": 0},
        {"defaultLeadTimeDays": 14, "atRiskWindowDays": True},
        {"defaultLeadTimeDays": 14, "atRiskWindowDays": False},
        {"defaultLeadTimeDays": "14", "atRiskWindowDays": 0},
        {"defaultLeadTimeDays": 14.0, "atRiskWindowDays": 0},
    ],
)
def test_scheduling_defaults__model__rejects_booleans_and_non_integers(
    payload: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        scheduling_config.SchedulingDefaults.model_validate(payload)


def test_scheduling_defaults__model__rejects_extra_keys() -> None:
    with pytest.raises(ValidationError) as exc_info:
        scheduling_config.SchedulingDefaults.model_validate(
            {
                "defaultLeadTimeDays": 14,
                "atRiskWindowDays": 0,
                "unexpectedKey": 1,
            }
        )
    assert any(error["type"] == "extra_forbidden" for error in exc_info.value.errors())


def test_scheduling_defaults__model__requires_both_fields() -> None:
    with pytest.raises(ValidationError):
        scheduling_config.SchedulingDefaults.model_validate({"defaultLeadTimeDays": 14})


# --------------------------------------------------------------------------
# Shipped defaults and the pure parse/fallback helpers (no ambient clock)
# --------------------------------------------------------------------------


def test_shipped_defaults_are_14_days_and_window_0() -> None:
    assert scheduling_config.SHIPPED_DEFAULT_LEAD_TIME_DAYS == 14
    assert scheduling_config.SHIPPED_DEFAULT_AT_RISK_WINDOW_DAYS == 0
    shipped = scheduling_config.SHIPPED_DEFAULTS
    assert shipped.default_lead_time_days == 14
    assert shipped.at_risk_window_days == 0


def test_parse_scheduling_defaults__valid_json_returns_model() -> None:
    parsed = scheduling_config.parse_scheduling_defaults(
        _json({"defaultLeadTimeDays": 21, "atRiskWindowDays": 10})
    )
    assert parsed.default_lead_time_days == 21
    assert parsed.at_risk_window_days == 10


def test_parse_scheduling_defaults__invalid_json_raises_validation_error() -> None:
    with pytest.raises(ValidationError):
        scheduling_config.parse_scheduling_defaults("{not json")


def test_parse_scheduling_defaults__out_of_range_raises_validation_error() -> None:
    with pytest.raises(ValidationError):
        scheduling_config.parse_scheduling_defaults(
            _json({"defaultLeadTimeDays": 0, "atRiskWindowDays": 0})
        )


def test_resolve_scheduling_defaults__missing_value_falls_back_to_shipped() -> None:
    for raw in (None, "", "   "):
        resolved, used_fallback = scheduling_config.resolve_scheduling_defaults(raw)
        assert resolved is scheduling_config.SHIPPED_DEFAULTS
        assert resolved.default_lead_time_days == 14
        assert resolved.at_risk_window_days == 0
        assert used_fallback is True


def test_resolve_scheduling_defaults__invalid_json_falls_back_to_given_fallback() -> (
    None
):
    last_known_good = _defaults(21, 10)
    resolved, used_fallback = scheduling_config.resolve_scheduling_defaults(
        "{not json", fallback=last_known_good
    )
    assert resolved is last_known_good
    assert used_fallback is True


def test_resolve_scheduling_defaults__invalid_value_falls_back_to_given_fallback() -> (
    None
):
    last_known_good = _defaults(21, 10)
    for raw in (
        _json({"defaultLeadTimeDays": 400, "atRiskWindowDays": 0}),
        _json({"defaultLeadTimeDays": True, "atRiskWindowDays": 0}),
        _json(
            {
                "defaultLeadTimeDays": 14,
                "atRiskWindowDays": 0,
                "extraKey": 1,
            }
        ),
    ):
        resolved, used_fallback = scheduling_config.resolve_scheduling_defaults(
            raw, fallback=last_known_good
        )
        assert resolved is last_known_good
        assert used_fallback is True


def test_resolve_scheduling_defaults__valid_value_ignores_fallback() -> None:
    fallback = _defaults(21, 10)
    resolved, used_fallback = scheduling_config.resolve_scheduling_defaults(
        _json({"defaultLeadTimeDays": 28, "atRiskWindowDays": 5}),
        fallback=fallback,
    )
    assert resolved.default_lead_time_days == 28
    assert resolved.at_risk_window_days == 5
    assert used_fallback is False


# --------------------------------------------------------------------------
# The reader: TTL cache, fallback and last-known-good
# --------------------------------------------------------------------------


def make_reader(
    ssm: FakeSSM,
    clock: Clock | None = None,
    *,
    parameter_name: str = PARAM,
    ttl_seconds: float = 30.0,
) -> scheduling_config.SchedulingDefaultsReader:
    return scheduling_config.SchedulingDefaultsReader(
        ssm=ssm,
        parameter_name=parameter_name,
        ttl_seconds=ttl_seconds,
        monotonic=clock if clock is not None else Clock(),
    )


def _valid_parameters() -> FakeSSM:
    ssm = FakeSSM()
    ssm.parameters[PARAM] = _json({"defaultLeadTimeDays": 21, "atRiskWindowDays": 10})
    return ssm


def test_reader__valid_parameter_is_parsed_and_served_within_ttl() -> None:
    ssm = _valid_parameters()
    clock = Clock()
    reader = make_reader(ssm, clock)
    first = reader.get()
    assert first.default_lead_time_days == 21
    assert first.at_risk_window_days == 10
    assert ssm.calls == [PARAM]
    # Within the TTL a change is not seen (the cache serves the fetched value).
    ssm.parameters[PARAM] = _json({"defaultLeadTimeDays": 28, "atRiskWindowDays": 5})
    clock.advance(10.0)
    assert reader.get() == first
    assert len(ssm.calls) == 1


def test_reader__cache_expiry_re_reads_the_parameter() -> None:
    ssm = _valid_parameters()
    clock = Clock()
    reader = make_reader(ssm, clock)
    assert reader.get().default_lead_time_days == 21
    clock.advance(29.0)
    assert reader.get().default_lead_time_days == 21
    assert len(ssm.calls) == 1
    ssm.parameters[PARAM] = _json({"defaultLeadTimeDays": 28, "atRiskWindowDays": 5})
    clock.advance(2.0)
    refreshed = reader.get()
    assert refreshed.default_lead_time_days == 28
    assert refreshed.at_risk_window_days == 5
    assert len(ssm.calls) == 2


def test_reader__ttl_is_never_longer_than_30_seconds() -> None:
    ssm = _valid_parameters()
    clock = Clock()
    reader = make_reader(ssm, clock, ttl_seconds=120.0)
    reader.get()
    clock.advance(31.0)
    reader.get()
    assert len(ssm.calls) == 2


def test_reader__missing_parameter_serves_shipped_defaults_with_warning_and_metric(
    metrics: _RecordingMetrics, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    ssm = FakeSSM()
    reader = make_reader(ssm)
    resolved = reader.get()
    assert resolved.default_lead_time_days == 14
    assert resolved.at_risk_window_days == 0
    assert metrics.count("SchedulingConfigFallbacks") == 1
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "scheduling-defaults" in warnings[0].getMessage()
    assert getattr(warnings[0], "source", None) == "shipped-defaults"
    assert getattr(warnings[0], "parameter", None) == PARAM
    assert getattr(warnings[0], "failure", None) == "ClientError"


def test_reader__invalid_json_serves_shipped_defaults_with_warning_and_metric(
    metrics: _RecordingMetrics, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    ssm = FakeSSM()
    ssm.parameters[PARAM] = "{not json"
    reader = make_reader(ssm)
    resolved = reader.get()
    assert resolved.default_lead_time_days == 14
    assert resolved.at_risk_window_days == 0
    assert metrics.count("SchedulingConfigFallbacks") == 1
    assert caplog.text.count("scheduling-defaults") >= 1
    assert "{not json" not in caplog.text


@pytest.mark.parametrize(
    "raw",
    [
        _json({"defaultLeadTimeDays": 0, "atRiskWindowDays": 0}),
        _json({"defaultLeadTimeDays": 366, "atRiskWindowDays": 0}),
        _json({"defaultLeadTimeDays": 14, "atRiskWindowDays": 366}),
    ],
)
def test_reader__out_of_range_parameter_serves_shipped_defaults(
    raw: str, metrics: _RecordingMetrics
) -> None:
    ssm = FakeSSM()
    ssm.parameters[PARAM] = raw
    reader = make_reader(ssm)
    resolved = reader.get()
    assert resolved is scheduling_config.SHIPPED_DEFAULTS
    assert metrics.count("SchedulingConfigFallbacks") == 1


@pytest.mark.parametrize(
    "raw",
    [
        _json({"defaultLeadTimeDays": True, "atRiskWindowDays": 0}),
        _json({"defaultLeadTimeDays": 14, "atRiskWindowDays": True}),
        _json(
            {
                "defaultLeadTimeDays": 14,
                "atRiskWindowDays": 0,
                "unexpectedKey": 1,
            }
        ),
    ],
)
def test_reader__boolean_or_extra_key_parameter_serves_shipped_defaults(
    raw: str, metrics: _RecordingMetrics
) -> None:
    ssm = FakeSSM()
    ssm.parameters[PARAM] = raw
    reader = make_reader(ssm)
    resolved = reader.get()
    assert resolved is scheduling_config.SHIPPED_DEFAULTS
    assert metrics.count("SchedulingConfigFallbacks") == 1


def test_reader__ssm_error_serves_shipped_defaults_with_warning_and_metric(
    metrics: _RecordingMetrics, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    ssm = FakeSSM()
    ssm.fail_with = ClientError(
        {"Error": {"Code": "ThrottlingException", "Message": "slow down"}},
        "GetParameter",
    )
    reader = make_reader(ssm)
    resolved = reader.get()
    assert resolved.default_lead_time_days == 14
    assert resolved.at_risk_window_days == 0
    assert metrics.count("SchedulingConfigFallbacks") == 1
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert getattr(warnings[0], "source", None) == "shipped-defaults"
    assert "slow down" not in caplog.text


def test_reader__last_known_good_is_served_on_ssm_failure_when_warm(
    metrics: _RecordingMetrics, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    ssm = _valid_parameters()
    clock = Clock()
    reader = make_reader(ssm, clock)
    first = reader.get()
    assert metrics.count("SchedulingConfigFallbacks") == 0
    ssm.fail_with = ClientError(
        {"Error": {"Code": "ThrottlingException", "Message": "slow down"}},
        "GetParameter",
    )
    clock.advance(31.0)
    served = reader.get()
    assert served == first
    assert served.default_lead_time_days == 21
    assert served.at_risk_window_days == 10
    assert metrics.count("SchedulingConfigFallbacks") == 1
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert getattr(warnings[0], "source", None) == "last-known-good"


def test_reader__last_known_good_is_served_on_invalid_parameter_when_warm(
    metrics: _RecordingMetrics,
) -> None:
    ssm = _valid_parameters()
    clock = Clock()
    reader = make_reader(ssm, clock)
    first = reader.get()
    ssm.parameters[PARAM] = _json({"defaultLeadTimeDays": 999, "atRiskWindowDays": 0})
    clock.advance(31.0)
    served = reader.get()
    assert served == first
    assert metrics.count("SchedulingConfigFallbacks") == 1


def test_reader__fallback_is_cached_for_the_ttl() -> None:
    ssm = FakeSSM()
    clock = Clock()
    reader = make_reader(ssm, clock)
    assert reader.get().default_lead_time_days == 14
    assert len(ssm.calls) == 1
    # Within the TTL the fallback outcome is cached: one bounded SSM attempt
    # per interval, not one per invocation.
    clock.advance(29.0)
    assert reader.get().default_lead_time_days == 14
    assert len(ssm.calls) == 1
    # A recovery within the next TTL window is picked up at expiry.
    ssm.parameters[PARAM] = _json({"defaultLeadTimeDays": 21, "atRiskWindowDays": 10})
    clock.advance(2.0)
    assert reader.get().default_lead_time_days == 21
    assert len(ssm.calls) == 2


@pytest.mark.parametrize(
    "response",
    [
        {"Parameter": {"Value": None}},
        {"Parameter": {"Value": 14}},
        {"Parameter": {}},
        {},
    ],
)
def test_reader__malformed_ssm_response_serves_shipped_defaults(
    response: dict[str, Any], metrics: _RecordingMetrics
) -> None:
    class MalformedSSM(FakeSSM):
        def get_parameter(self, *, Name: str) -> dict[str, Any]:
            self.calls.append(Name)
            return response

    ssm = MalformedSSM()
    reader = make_reader(ssm)
    resolved = reader.get()
    assert resolved is scheduling_config.SHIPPED_DEFAULTS
    assert metrics.count("SchedulingConfigFallbacks") == 1


# --------------------------------------------------------------------------
# Environment configuration and the module-level reader
# --------------------------------------------------------------------------


def test_scheduling_defaults_parameter_name__defaults_to_dev_parameter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SCHEDULING_DEFAULTS_PARAMETER", raising=False)
    assert (
        scheduling_config.SCHEDULING_DEFAULTS_PARAMETER
        == "/galaxy/dev/platform/scheduling-defaults"
    )
    assert (
        scheduling_config.scheduling_defaults_parameter_name()
        == "/galaxy/dev/platform/scheduling-defaults"
    )


def test_scheduling_defaults_parameter_name__env_override_and_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "SCHEDULING_DEFAULTS_PARAMETER", "/galaxy/prod/platform/scheduling-defaults"
    )
    assert (
        scheduling_config.scheduling_defaults_parameter_name()
        == "/galaxy/prod/platform/scheduling-defaults"
    )
    monkeypatch.setenv("SCHEDULING_DEFAULTS_PARAMETER", "   ")
    assert (
        scheduling_config.scheduling_defaults_parameter_name()
        == scheduling_config.SCHEDULING_DEFAULTS_PARAMETER
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 30.0),
        ("12", 12.0),
        ("0.5", 0.5),
        ("30", 30.0),
        ("60", 30.0),
        ("0", 30.0),
        ("-5", 30.0),
        ("abc", 30.0),
        ("nan", 30.0),
        ("inf", 30.0),
    ],
)
def test_scheduling_defaults_ttl_seconds__env_with_default_and_cap(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float
) -> None:
    assert scheduling_config.SCHEDULING_DEFAULTS_TTL_SECONDS == 30
    if raw is None:
        monkeypatch.delenv("SCHEDULING_DEFAULTS_TTL_SECONDS", raising=False)
    else:
        monkeypatch.setenv("SCHEDULING_DEFAULTS_TTL_SECONDS", raw)
    assert scheduling_config.scheduling_defaults_ttl_seconds() == expected


def test_reader__defaults_parameter_name_and_ttl_come_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCHEDULING_DEFAULTS_PARAMETER", PARAM)
    monkeypatch.setenv("SCHEDULING_DEFAULTS_TTL_SECONDS", "10")
    ssm = _valid_parameters()
    clock = Clock()
    reader = scheduling_config.SchedulingDefaultsReader(ssm=ssm, monotonic=clock)
    assert reader.parameter_name == PARAM
    assert reader.ttl_seconds == 10.0
    assert reader.get().default_lead_time_days == 21
    assert ssm.calls == [PARAM]
    # The env-configured TTL (10 s) is honoured.
    clock.advance(9.0)
    reader.get()
    assert len(ssm.calls) == 1
    clock.advance(2.0)
    reader.get()
    assert len(ssm.calls) == 2


def test_module_reader__is_lazy_uses_boto3_ssm_and_is_resettable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import boto3

    monkeypatch.setenv("SCHEDULING_DEFAULTS_PARAMETER", PARAM)
    ssm = _valid_parameters()
    captured: dict[str, Any] = {}

    def fake_client(service_name: str, **kwargs: Any) -> FakeSSM:
        captured["service_name"] = service_name
        captured["kwargs"] = kwargs
        return ssm

    monkeypatch.setattr(boto3, "client", fake_client)
    scheduling_config.reset_scheduling_defaults_reader()
    try:
        reader = scheduling_config.get_scheduling_defaults_reader()
        assert isinstance(reader, scheduling_config.SchedulingDefaultsReader)
        assert captured["service_name"] == "ssm"
        assert captured["kwargs"]["region_name"] == "us-east-2"
        assert reader.parameter_name == PARAM
        # The lazy reader is reused (one per execution environment).
        assert scheduling_config.get_scheduling_defaults_reader() is reader
        defaults = scheduling_config.get_scheduling_defaults()
        assert defaults.default_lead_time_days == 21
        assert defaults.at_risk_window_days == 10
        assert ssm.calls == [PARAM]
    finally:
        scheduling_config.reset_scheduling_defaults_reader()
    assert scheduling_config._reader is None


def test_module_reader__set_and_get_scheduling_defaults_use_the_injected_reader() -> (
    None
):
    class FixedReader:
        def get(self) -> scheduling_config.SchedulingDefaults:
            return _defaults(28, 5)

    injected = FixedReader()
    scheduling_config.set_scheduling_defaults_reader(injected)
    try:
        assert scheduling_config.get_scheduling_defaults_reader() is injected
        defaults = scheduling_config.get_scheduling_defaults()
        assert defaults.default_lead_time_days == 28
        assert defaults.at_risk_window_days == 5
    finally:
        scheduling_config.reset_scheduling_defaults_reader()

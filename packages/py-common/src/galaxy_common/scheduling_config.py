"""Shared scheduling-defaults reader (add-four-date-model, task 1.2, ADR-0034).

One SSM JSON parameter — ``/galaxy/<env>/platform/scheduling-defaults`` —
holds the platform's scheduling defaults: ``defaultLeadTimeDays`` (shipped at
14, bounds 1..365) and ``atRiskWindowDays`` (shipped at 0 = disabled, bounds
0..365). One shared reader serves orchestration and project-management so both
components always see the same values; operations change them with no deploy.

Failure behaviour (design › Configuration, ADR-0034):

- the closed Pydantic model rejects unknown keys, booleans/non-integers and
  out-of-range values, so a typo can never widen or shrink the rules;
- on a read or parse failure the reader serves the **last-known-good** value
  when the cache holds one, else the **shipped defaults** (14, 0), and always
  logs a warning and increments the ``SchedulingConfigFallbacks`` metric;
- the in-memory cache is TTL-bounded by a monotonic clock at ≤ 30 s (the
  fallback outcome is cached for the TTL too, so an outage costs at most one
  SSM attempt per interval).

Usage in a service::

    from galaxy_common.scheduling_config import get_scheduling_defaults

    defaults = get_scheduling_defaults()  # cached; never raises
    lead_time_days = defaults.default_lead_time_days
    at_risk_window_days = defaults.at_risk_window_days

Parsing and fallback resolution are pure functions with no ambient clock and
no I/O (:func:`parse_scheduling_defaults`, :func:`resolve_scheduling_defaults`)
so callers can test them deterministically; :class:`SchedulingDefaultsReader`
is the cached SSM adapter. Service tests inject a fake provider with
:func:`set_scheduling_defaults_reader` (and clear it with
:func:`reset_scheduling_defaults_reader`).
"""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable
from typing import Any, Final, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from galaxy_common.observability import setup_observability

__all__ = [
    "SCHEDULING_DEFAULTS_PARAMETER",
    "SCHEDULING_DEFAULTS_PARAMETER_ENV_VAR",
    "SCHEDULING_DEFAULTS_TTL_SECONDS",
    "SCHEDULING_DEFAULTS_TTL_SECONDS_ENV_VAR",
    "SHIPPED_DEFAULTS",
    "SHIPPED_DEFAULT_AT_RISK_WINDOW_DAYS",
    "SHIPPED_DEFAULT_LEAD_TIME_DAYS",
    "SchedulingDefaults",
    "SchedulingDefaultsProvider",
    "SchedulingDefaultsReader",
    "SsmClient",
    "get_scheduling_defaults",
    "get_scheduling_defaults_reader",
    "parse_scheduling_defaults",
    "reset_scheduling_defaults_reader",
    "resolve_scheduling_defaults",
    "scheduling_defaults_parameter_name",
    "scheduling_defaults_ttl_seconds",
    "set_scheduling_defaults_reader",
]

#: Shipped platform default lead time in days (ADR-0034; bounds 1..365).
SHIPPED_DEFAULT_LEAD_TIME_DAYS: Final[int] = 14

#: Shipped at-risk window in days (0 = disabled, strict ``forecast > basis``).
SHIPPED_DEFAULT_AT_RISK_WINDOW_DAYS: Final[int] = 0

# Module-level observability (same pattern as the shared outbox tail): the
# logger carries correlation_id and redacts secrets, and the metric lands in
# the service's POWERTOOLS_METRICS_NAMESPACE.
_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics


class SsmClient(Protocol):
    """The injectable seam for the SSM read (a boto3 ssm client or a fake)."""

    def get_parameter(self, *, Name: str) -> dict[str, Any]: ...


class SchedulingDefaults(BaseModel):
    """The closed SSM scheduling-defaults schema (design › Configuration).

    ``defaultLeadTimeDays`` is the platform default lead time (shipped at 14,
    bounds 1..365); ``atRiskWindowDays`` is the at-risk window (shipped at 0 =
    disabled, bounds 0..365). ``extra=forbid`` refuses unknown keys and strict
    mode refuses booleans, strings and floats for the integer fields.
    """

    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        strict=True,
        frozen=True,
    )

    default_lead_time_days: int = Field(alias="defaultLeadTimeDays", ge=1, le=365)
    at_risk_window_days: int = Field(alias="atRiskWindowDays", ge=0, le=365)


#: The shipped defaults served when the parameter is missing or invalid.
SHIPPED_DEFAULTS: Final[SchedulingDefaults] = SchedulingDefaults.model_validate(
    {
        "defaultLeadTimeDays": SHIPPED_DEFAULT_LEAD_TIME_DAYS,
        "atRiskWindowDays": SHIPPED_DEFAULT_AT_RISK_WINDOW_DAYS,
    }
)

#: Default SSM parameter name (``/galaxy/<env>/platform/scheduling-defaults``).
SCHEDULING_DEFAULTS_PARAMETER: Final[str] = "/galaxy/dev/platform/scheduling-defaults"

#: Default in-memory cache TTL in seconds (never above 30 s — ADR-0034).
SCHEDULING_DEFAULTS_TTL_SECONDS: Final[int] = 30

#: Environment variable overriding the parameter name.
SCHEDULING_DEFAULTS_PARAMETER_ENV_VAR: Final[str] = "SCHEDULING_DEFAULTS_PARAMETER"

#: Environment variable overriding the cache TTL in seconds.
SCHEDULING_DEFAULTS_TTL_SECONDS_ENV_VAR: Final[str] = "SCHEDULING_DEFAULTS_TTL_SECONDS"


def scheduling_defaults_parameter_name() -> str:
    """The configured SSM parameter name (env override, else the dev default)."""
    raw = os.environ.get(SCHEDULING_DEFAULTS_PARAMETER_ENV_VAR, "").strip()
    return raw or SCHEDULING_DEFAULTS_PARAMETER


def scheduling_defaults_ttl_seconds() -> float:
    """The configured cache TTL in seconds.

    ``SCHEDULING_DEFAULTS_TTL_SECONDS`` overrides the 30 s default; a blank,
    non-numeric, non-finite or non-positive value falls back to the default
    and any value above 30 s is capped at 30 s (ADR-0034: TTL ≤ 30 s).
    """
    raw = os.environ.get(SCHEDULING_DEFAULTS_TTL_SECONDS_ENV_VAR)
    if raw is None or not raw.strip():
        return float(SCHEDULING_DEFAULTS_TTL_SECONDS)
    try:
        value = float(raw.strip())
    except ValueError:
        return float(SCHEDULING_DEFAULTS_TTL_SECONDS)
    return _clamp_ttl(value)


class SchedulingDefaultsProvider(Protocol):
    """Anything exposing the current defaults (the reader or a test double)."""

    def get(self) -> SchedulingDefaults: ...


def parse_scheduling_defaults(raw: str) -> SchedulingDefaults:
    """Validate the SSM JSON document against the closed model.

    Pure function with no ambient clock and no I/O; invalid JSON, a missing
    field, an unknown key, a boolean/non-integer value or an out-of-range
    value raises :class:`pydantic.ValidationError`.
    """
    return SchedulingDefaults.model_validate_json(raw)


def resolve_scheduling_defaults(
    raw: str | None,
    *,
    fallback: SchedulingDefaults = SHIPPED_DEFAULTS,
) -> tuple[SchedulingDefaults, bool]:
    """Resolve a raw SSM parameter value to defaults, or to ``fallback``.

    Pure function (no clock, no I/O): an absent or blank value and any
    unparseable/invalid document yield ``(fallback, True)``; a valid document
    yields ``(parsed, False)``. The caller chooses the fallback (the
    last-known-good cached value when warm, else the shipped defaults) and
    owns the warning log and metric.
    """
    if raw is None or not raw.strip():
        return fallback, True
    try:
        return parse_scheduling_defaults(raw), False
    except ValidationError:
        return fallback, True


def _clamp_ttl(ttl_seconds: float) -> float:
    """Cap the cache TTL at 30 s (ADR-0034); invalid input yields the default."""
    if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
        return float(SCHEDULING_DEFAULTS_TTL_SECONDS)
    return min(float(ttl_seconds), float(SCHEDULING_DEFAULTS_TTL_SECONDS))


class SchedulingDefaultsReader:
    """The cached SSM scheduling-defaults reader (ADR-0034).

    Reads ``{"defaultLeadTimeDays", "atRiskWindowDays"}`` from SSM with a
    monotonic in-process TTL cache (never more than 30 s). On a read or parse
    failure it serves the last-known-good value if one was ever cached, else
    the shipped defaults (14, 0); either way it logs a warning and increments
    the ``SchedulingConfigFallbacks`` metric. The fallback outcome is cached
    for the TTL as well, so an outage costs at most one SSM attempt per
    interval rather than one per invocation.
    """

    def __init__(
        self,
        *,
        ssm: SsmClient,
        parameter_name: str | None = None,
        ttl_seconds: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ssm = ssm
        self._parameter_name = (
            parameter_name
            if parameter_name is not None
            else scheduling_defaults_parameter_name()
        )
        self._ttl_seconds = _clamp_ttl(
            ttl_seconds
            if ttl_seconds is not None
            else scheduling_defaults_ttl_seconds()
        )
        self._monotonic = monotonic
        self._cached: SchedulingDefaults | None = None
        self._fetched_at: float | None = None
        self._last_known_good: SchedulingDefaults | None = None

    @property
    def parameter_name(self) -> str:
        """The SSM parameter name this reader reads."""
        return self._parameter_name

    @property
    def ttl_seconds(self) -> float:
        """The effective cache TTL in seconds (≤ 30)."""
        return self._ttl_seconds

    def get(self) -> SchedulingDefaults:
        """The current scheduling defaults (cached for at most the TTL)."""
        now = self._monotonic()
        if (
            self._cached is not None
            and self._fetched_at is not None
            and now - self._fetched_at < self._ttl_seconds
        ):
            return self._cached

        fallback = (
            self._last_known_good
            if self._last_known_good is not None
            else SHIPPED_DEFAULTS
        )
        fallback_source = (
            "last-known-good"
            if self._last_known_good is not None
            else "shipped-defaults"
        )

        failure: str | None = None
        raw: str | None = None
        try:
            response = self._ssm.get_parameter(Name=self._parameter_name)
            value = response["Parameter"]["Value"]
            if not isinstance(value, str):
                raise TypeError("SSM parameter Value is not a string")
            raw = value
        except Exception as exc:  # noqa: BLE001 — outage/not-found/malformed
            failure = type(exc).__name__

        if failure is None:
            resolved, used_fallback = resolve_scheduling_defaults(
                raw, fallback=fallback
            )
        else:
            resolved, used_fallback = fallback, True

        if used_fallback:
            _logger.warning(
                "scheduling-defaults fallback in use",
                extra={
                    "parameter": self._parameter_name,
                    "failure": failure or "ValidationError",
                    "source": fallback_source,
                },
            )
            _metrics.add_metric("SchedulingConfigFallbacks", "Count", 1)
        else:
            self._last_known_good = resolved

        self._cached = resolved
        self._fetched_at = now
        return resolved


def _default_ssm_client() -> SsmClient:
    """The lazy production SSM client (import stays inside; us-east-2 only)."""
    import boto3

    client: SsmClient = boto3.client("ssm", region_name="us-east-2")
    return client


_reader: SchedulingDefaultsProvider | None = None


def get_scheduling_defaults_reader() -> SchedulingDefaultsProvider:
    """The module-level defaults provider (one per execution environment).

    Lazily builds a :class:`SchedulingDefaultsReader` with the production
    SSM client and the environment-configured parameter name and TTL. Tests
    inject a double via :func:`set_scheduling_defaults_reader`.
    """
    global _reader
    if _reader is None:
        _reader = SchedulingDefaultsReader(
            ssm=_default_ssm_client(),
            parameter_name=scheduling_defaults_parameter_name(),
            ttl_seconds=scheduling_defaults_ttl_seconds(),
        )
    return _reader


def set_scheduling_defaults_reader(reader: SchedulingDefaultsProvider | None) -> None:
    """Inject a provider (tests) or clear it with ``None``."""
    global _reader
    _reader = reader


def reset_scheduling_defaults_reader() -> None:
    """Drop the module-level provider (test teardown / cache bypass)."""
    set_scheduling_defaults_reader(None)


def get_scheduling_defaults() -> SchedulingDefaults:
    """The current scheduling defaults (from the module-level reader)."""
    return get_scheduling_defaults_reader().get()

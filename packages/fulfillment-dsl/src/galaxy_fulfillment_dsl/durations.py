"""ISO-8601 duration parsing and normalization (design › DSL 1.0).

Accepted form: ``P[nD][T[nH][nM][nS]]`` — no years, months or weeks; strictly
positive; at most ``P365D`` (a guard against unbounded waits; the 1-year durable
limit is handled by orchestration's rollover, not by the catalog).
"""

from __future__ import annotations

import re

__all__ = [
    "MAX_DURATION_SECONDS",
    "InvalidDurationError",
    "format_seconds",
    "normalize_duration",
    "parse_duration",
]

MAX_DURATION_SECONDS = 365 * 86_400

_DURATION_RE = re.compile(
    r"^P(?=\d|T\d)(?:(\d{1,9})D)?(?:T(?=\d)(?:(\d{1,9})H)?(?:(\d{1,9})M)?(?:(\d{1,9})S)?)?$"
)


class InvalidDurationError(ValueError):
    """The text is not an acceptable duration (message never echoes long input)."""


def parse_duration(text: object) -> int:
    """Total seconds of ``text``; raises :class:`InvalidDurationError`."""
    if not isinstance(text, str) or len(text) > 40:
        raise InvalidDurationError("duration must be a string like P1DT2H")
    match = _DURATION_RE.fullmatch(text)
    if match is None:
        raise InvalidDurationError(
            "duration must match P[nD][T[nH][nM][nS]] (no years, months or weeks)"
        )
    days, hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())
    total = days * 86_400 + hours * 3_600 + minutes * 60 + seconds
    if total <= 0:
        raise InvalidDurationError("duration must be greater than zero")
    if total > MAX_DURATION_SECONDS:
        raise InvalidDurationError("duration must not exceed P365D")
    return total


def format_seconds(total: int) -> str:
    """Canonical ``P[nD][T[nH][nM][nS]]`` text; zero components omitted."""
    if total <= 0:
        raise InvalidDurationError("duration must be greater than zero")
    days, rest = divmod(total, 86_400)
    hours, rest = divmod(rest, 3_600)
    minutes, seconds = divmod(rest, 60)
    out = "P"
    if days:
        out += f"{days}D"
    if hours or minutes or seconds:
        out += "T"
        if hours:
            out += f"{hours}H"
        if minutes:
            out += f"{minutes}M"
        if seconds:
            out += f"{seconds}S"
    return out


def normalize_duration(text: object) -> str:
    """``PT90S`` → ``PT1M30S``; ``PT24H`` → ``P1D``."""
    return format_seconds(parse_duration(text))

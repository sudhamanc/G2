"""Normalised cache-usage accounting for LiteLLM responses (design › Prompt
prefix and caching › Cache-usage surfacing).

Provider responses report prompt-cache usage in different shapes: OpenAI-style
``prompt_tokens_details.cached_tokens`` and Anthropic/LiteLLM top-level
``cache_read_input_tokens`` / ``cache_creation_input_tokens``. The runtime uses
one normalised :class:`CacheUsage` for trace metadata, logs, metrics and the
live evaluation budget.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class CacheUsage:
    """Normalised prompt-side token usage for one model call."""

    input_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int
    cache_ratio: float


def _as_int(value: Any) -> int:
    """Coerce a token count to an int; missing/None/bool/other → 0."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    return 0


def _input_tokens(usage: Mapping[str, Any]) -> int:
    raw = usage.get("prompt_tokens")
    if raw is None:
        raw = usage.get("input_tokens")
    return _as_int(raw)


def _cache_read_input_tokens(usage: Mapping[str, Any]) -> int:
    raw = usage.get("cache_read_input_tokens")
    if raw is not None:
        return _as_int(raw)
    details = usage.get("prompt_tokens_details")
    if isinstance(details, Mapping):
        return _as_int(details.get("cached_tokens"))
    return 0


def _cache_creation_input_tokens(usage: Mapping[str, Any]) -> int:
    return _as_int(usage.get("cache_creation_input_tokens"))


def cache_usage_from_litellm(usage: Mapping[str, Any]) -> CacheUsage:
    """Normalise a LiteLLM usage mapping into :class:`CacheUsage`.

    ``input_tokens`` is ``prompt_tokens`` (all prompt tokens, cache hits
    included) or ``input_tokens`` when that key is absent. Cache reads come
    from ``cache_read_input_tokens`` and fall back to
    ``prompt_tokens_details.cached_tokens``. ``cache_ratio`` is
    ``cache_read_input_tokens / input_tokens`` (``0.0`` when input tokens are
    0). Non-numeric or missing fields count as 0.
    """
    input_tokens = _input_tokens(usage)
    cache_read_input_tokens = _cache_read_input_tokens(usage)
    cache_creation_input_tokens = _cache_creation_input_tokens(usage)
    cache_ratio = cache_read_input_tokens / input_tokens if input_tokens > 0 else 0.0
    return CacheUsage(
        input_tokens=input_tokens,
        cache_read_input_tokens=cache_read_input_tokens,
        cache_creation_input_tokens=cache_creation_input_tokens,
        cache_ratio=cache_ratio,
    )

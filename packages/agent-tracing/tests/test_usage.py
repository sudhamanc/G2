"""Task 1.1 tests: galaxy_agent_tracing.usage.cache_usage_from_litellm.

Covers the four LiteLLM usage shapes (OpenAI ``prompt_tokens_details``,
Anthropic ``input_tokens`` + top-level cache fields, the combined LiteLLM
``Usage`` shape, and a cache-free usage) plus the zero-input ratio.
"""

import pytest

from galaxy_agent_tracing import CacheUsage, cache_usage_from_litellm


def test_openai_prompt_tokens_details_shape() -> None:
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 50,
        "total_tokens": 1050,
        "prompt_tokens_details": {"cached_tokens": 600},
    }
    result = cache_usage_from_litellm(usage)
    assert result == CacheUsage(
        input_tokens=1000,
        cache_read_input_tokens=600,
        cache_creation_input_tokens=0,
        cache_ratio=0.6,
    )


def test_anthropic_input_tokens_and_cache_fields_shape() -> None:
    usage = {
        "input_tokens": 1000,
        "output_tokens": 50,
        "cache_read_input_tokens": 600,
        "cache_creation_input_tokens": 100,
    }
    result = cache_usage_from_litellm(usage)
    assert result.input_tokens == 1000
    assert result.cache_read_input_tokens == 600
    assert result.cache_creation_input_tokens == 100
    assert result.cache_ratio == pytest.approx(0.6)


def test_combined_litellm_usage_shape_explicit_cache_fields_win() -> None:
    usage = {
        "prompt_tokens": 1100,
        "completion_tokens": 50,
        "cache_read_input_tokens": 500,
        "cache_creation_input_tokens": 100,
        "prompt_tokens_details": {"cached_tokens": 999},
    }
    result = cache_usage_from_litellm(usage)
    assert result == CacheUsage(
        input_tokens=1100,
        cache_read_input_tokens=500,
        cache_creation_input_tokens=100,
        cache_ratio=pytest.approx(500 / 1100),
    )


def test_cache_free_usage_shape_has_no_cache_tokens() -> None:
    result = cache_usage_from_litellm({"prompt_tokens": 120, "completion_tokens": 10})
    assert result == CacheUsage(
        input_tokens=120,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
        cache_ratio=0.0,
    )


def test_zero_input_tokens_gives_zero_ratio() -> None:
    result = cache_usage_from_litellm(
        {"prompt_tokens": 0, "prompt_tokens_details": {"cached_tokens": 0}}
    )
    assert result == CacheUsage(0, 0, 0, 0.0)
    assert result.cache_ratio == 0.0


def test_zero_input_tokens_with_cache_read_still_gives_zero_ratio() -> None:
    result = cache_usage_from_litellm(
        {"input_tokens": 0, "cache_read_input_tokens": 500}
    )
    assert result.input_tokens == 0
    assert result.cache_read_input_tokens == 500
    assert result.cache_ratio == 0.0


def test_absent_and_none_fields_are_treated_as_zero() -> None:
    usage = {
        "prompt_tokens": None,
        "input_tokens": 80,
        "cache_read_input_tokens": None,
        "cache_creation_input_tokens": None,
        "prompt_tokens_details": None,
    }
    result = cache_usage_from_litellm(usage)
    assert result == CacheUsage(80, 0, 0, 0.0)


def test_empty_usage_returns_zeros() -> None:
    assert cache_usage_from_litellm({}) == CacheUsage(0, 0, 0, 0.0)


def test_usage_api_is_exported_from_package_root() -> None:
    import galaxy_agent_tracing
    from galaxy_agent_tracing import usage

    assert galaxy_agent_tracing.CacheUsage is usage.CacheUsage
    assert (
        galaxy_agent_tracing.cache_usage_from_litellm is usage.cache_usage_from_litellm
    )

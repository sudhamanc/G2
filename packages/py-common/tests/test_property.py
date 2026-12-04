"""Hypothesis property tests (task 10.2, test-engineer).

Property-level strengthening of four library guarantees:

1. correlation-id validation accepts/rejects exactly per ``CORRELATION_ID_RE``
   (req: Correlation-aware structured logging; threat-model TM-02);
2. ``assert_no_secrets`` never passes a payload containing any fixture secret
   shape, at any nesting depth (req: Secrets never appear in logs, errors or
   events; TM-03);
3. ``build_envelope`` always emits the required CloudEvents fields and
   extensions for arbitrary valid ``EventSpec``s (req: Event envelope follows
   the platform event convention);
4. OCC retry never exceeds the bound for arbitrary conflict scripts (req:
   Data access retries serialization conflicts with bounded jittered backoff).
"""

from __future__ import annotations

import string
from typing import Any

import psycopg.errors
import pytest
from fakes import FakeExecutor, FakeProvider
from hypothesis import given, settings
from hypothesis import strategies as st

from galaxy_common.db import OccExhaustedError, RetryPolicy, transaction
from galaxy_common.events import EventSpec, build_envelope
from galaxy_common.observability import (
    CORRELATION_HEADER,
    CORRELATION_ID_RE,
    resolve_correlation_id,
)
from galaxy_common.secrets import SecretLeakError, assert_no_secrets

# ---------------------------------------------------------------------------
# Fixtures: every value below matches at least one SECRET_VALUE_PATTERNS entry.
# ---------------------------------------------------------------------------

SECRET_FIXTURES = [
    "AKIAIOSFODNN7EXAMPLE",  # AWS access key id
    "ASIAIOSFODNN7EXAMPLE",  # AWS temporary access key id
    "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",  # 40-char secret access key
    "Bearer eyJhbGciOiJIUzI1NiJ9.c29tZS5wYXlsb2FkLnNpZw",  # bearer token
    "password=hunter2-secret-value",  # key=value secret shape
]

# Arbitrary JSON-ish payload fragments that never look secret on their own.
CLEAN_TEXT = st.text(
    alphabet=string.ascii_letters + string.digits + " -_.", min_size=1, max_size=12
)


def _nested_payload(secret: str, depth: int) -> dict[str, Any]:
    """Embed ``secret`` at an arbitrary nesting depth inside a clean payload."""
    payload: dict[str, Any] = {"safe": "accepted", "count": 1}
    node = payload
    for i in range(depth):
        child: dict[str, Any] = {"safe": f"level-{i}"}
        node["nested"] = child
        node = child
    node["injected"] = secret
    return payload


# ---------------------------------------------------------------------------
# 1. Correlation-id validation is exactly CORRELATION_ID_RE
# ---------------------------------------------------------------------------


@given(st.text(max_size=80))
def test_property_correlation_id_accepts_exactly_per_regex(value: str) -> None:
    """resolve_correlation_id returns the value verbatim iff it matches the regex;
    otherwise a fresh, valid id is generated (TM-02)."""
    resolved = resolve_correlation_id({CORRELATION_HEADER: value})
    valid = CORRELATION_ID_RE.match(value) is not None
    if valid:
        assert resolved == value
    else:
        # Never echoes the rejected value; always returns a valid fresh id.
        assert resolved != value
        assert resolved is not None
        assert CORRELATION_ID_RE.match(resolved) is not None


@given(
    st.text(
        alphabet=st.sampled_from(string.ascii_letters + string.digits + "._-"),
        min_size=1,
        max_size=64,
    )
)
def test_property_any_in_charset_id_within_bound_is_accepted(value: str) -> None:
    """Every string over the allowed charset within the length bound is valid."""
    assert resolve_correlation_id({CORRELATION_HEADER: value}) == value


# ---------------------------------------------------------------------------
# 2. assert_no_secrets never passes a payload containing a fixture secret
# ---------------------------------------------------------------------------


@given(st.sampled_from(SECRET_FIXTURES), st.integers(min_value=0, max_value=5))
def test_property_secret_fixture_always_rejected(secret: str, depth: int) -> None:
    """A fixture secret embedded at any depth in any clean payload is rejected
    (fail-closed, at every nesting level)."""
    with pytest.raises(SecretLeakError):
        assert_no_secrets(_nested_payload(secret, depth))


@given(st.lists(st.fixed_dictionaries({"safe": CLEAN_TEXT}), max_size=4))
def test_property_clean_payloads_pass(items: list[dict[str, str]]) -> None:
    """Payloads with no secret-shaped strings pass (no false block on clean data
    beyond the documented 40-char trade-off, which CLEAN_TEXT cannot reach)."""
    assert_no_secrets({"items": items, "state": "accepted"})


# ---------------------------------------------------------------------------
# 3. build_envelope always emits the required CloudEvents fields
# ---------------------------------------------------------------------------

# CloudEvents-safe tokens for component/event_type/subject (no spaces or
# characters the SDK would need to escape).
TOKEN = st.text(
    alphabet=st.sampled_from(string.ascii_letters + string.digits + "-_"),
    min_size=1,
    max_size=24,
)
CORR_ID = st.from_regex(r"[A-Za-z0-9._-]{1,64}", fullmatch=True)


@given(TOKEN, TOKEN, TOKEN, CORR_ID, st.one_of(st.none(), TOKEN))
@settings(max_examples=50)
def test_property_envelope_required_fields(
    component: str, event_type: str, subject: str, corr_id: str, order_id: str | None
) -> None:
    """For arbitrary valid EventSpecs: specversion 1.0, type/source/subject per
    the convention, non-empty id, correlationid always, orderid iff set, and a
    data payload carrying the four TMF fields."""
    spec = EventSpec(
        component=component,
        event_type=event_type,
        subject=subject,
        event={"resource": {"id": subject}},
        order_id=order_id,
    )
    envelope = build_envelope(spec, correlation_id=corr_id)

    assert envelope["specversion"] == "1.0"
    assert envelope["type"] == f"galaxy.{component}.{event_type}"
    assert envelope["source"] == f"urn:galaxy:{component}"
    assert envelope["subject"] == subject
    assert envelope["id"]  # non-empty
    assert envelope["correlationid"] == corr_id
    if order_id is None:
        assert "orderid" not in envelope
    else:
        assert envelope["orderid"] == order_id
    data = envelope["data"]
    assert envelope["id"] == data["eventId"]  # one id for dedupe
    assert data["eventId"]
    assert data["eventTime"]
    assert data["eventType"] == event_type
    assert data["correlationId"] == corr_id


# ---------------------------------------------------------------------------
# 4. OCC retry never exceeds the bound for arbitrary conflict scripts
# ---------------------------------------------------------------------------


@given(
    st.lists(st.booleans(), min_size=0, max_size=12),  # True = this attempt conflicts
    st.integers(min_value=1, max_value=6),
)
def test_property_occ_attempts_never_exceed_bound(
    conflict_script: list[bool], max_attempts: int
) -> None:
    """For any conflict script: the transaction either succeeds within the
    bound or raises OccExhaustedError with attempts == max_attempts — never
    more attempts, never an infinite loop. Sleep delays stay within the
    jittered bound."""
    policy = RetryPolicy(max_attempts=max_attempts, base_delay_s=0.05, max_delay_s=2.0)
    conn = FakeExecutor()
    provider = FakeProvider(conn)
    sleeps: list[float] = []
    attempts = {"n": 0}

    def work(_conn: Any) -> str:
        idx = attempts["n"]
        attempts["n"] += 1
        if idx < len(conflict_script) and conflict_script[idx]:
            raise psycopg.errors.SerializationFailure("serialization conflict")
        return "done"

    if len(conflict_script) >= max_attempts and all(conflict_script[:max_attempts]):
        # Every attempt within the bound conflicts -> exhaustion at the bound.
        with pytest.raises(OccExhaustedError) as exc_info:
            transaction(work, provider=provider, retry=policy, sleep=sleeps.append)
        assert exc_info.value.attempts == max_attempts
        assert attempts["n"] == max_attempts
    else:
        result = transaction(work, provider=provider, retry=policy, sleep=sleeps.append)
        assert result == "done"
        assert attempts["n"] <= max_attempts

    # Invariant for every script: attempts never exceed the bound, and every
    # sleep delay is within the full-jitter ceiling for its attempt index.
    assert attempts["n"] <= max_attempts
    for i, delay in enumerate(sleeps):
        assert 0.0 <= delay <= min(policy.max_delay_s, policy.base_delay_s * 2**i)

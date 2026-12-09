"""Unit tests for galaxy_common.observability (tasks 2.1, 2.2).

No AWS environment required: Powertools Logger/Tracer/Metrics are safe
outside Lambda, and the async-invocation helper takes an injectable client.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

from galaxy_common.observability import (
    CORRELATION_HEADER,
    CORRELATION_ID_RE,
    GALAXY_CONTEXT_KEY,
    get_correlation,
    invoke_async,
    new_correlation_id,
    resolve_correlation_id,
    resolve_correlation_value,
    restore_correlation,
    setup_observability,
    stamp_async_invocation,
    use_correlation,
)

VALID_ID = "corr-abc-123"


# --------------------------------------------------------------------------
# 2.1 — request path
# --------------------------------------------------------------------------


def test_inherited_echoed() -> None:
    """A valid inbound header is inherited verbatim (case-insensitive)."""
    assert resolve_correlation_id({CORRELATION_HEADER: VALID_ID}) == VALID_ID
    assert resolve_correlation_id({"x-correlation-id": VALID_ID}) == VALID_ID

    with use_correlation(VALID_ID, order_id="ord-9") as ctx:
        assert ctx.correlation_id == VALID_ID
        assert ctx.order_id == "ord-9"
        assert get_correlation() is ctx
    assert get_correlation() is None


def test_generated_when_missing() -> None:
    """Absent header -> None from resolve; generated ids are valid and fresh."""
    assert resolve_correlation_id({}) is None
    assert resolve_correlation_id({"content-type": "application/json"}) is None

    generated = new_correlation_id()
    assert generated
    assert CORRELATION_ID_RE.match(generated) is not None
    assert generated != new_correlation_id()


def test_records_parse_with_required_fields(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every emitted JSON record carries correlation_id, level and message."""
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-observability-test")
    obs = setup_observability()

    with use_correlation(VALID_ID):
        obs.logger.info("record one")
    # A record emitted with no active context still gets a generated id.
    obs.logger.info("record two")

    records = [
        json.loads(line)
        for line in capsys.readouterr().out.splitlines()
        if line.strip()
    ]
    assert records, "expected at least one JSON log record"
    for record in records:
        assert record.get("correlation_id")
        assert record.get("level")
        assert record.get("message")

    first = next(r for r in records if r["message"] == "record one")
    second = next(r for r in records if r["message"] == "record two")
    assert first["correlation_id"] == VALID_ID
    assert second["correlation_id"] != VALID_ID
    assert CORRELATION_ID_RE.match(second["correlation_id"]) is not None


@pytest.mark.parametrize(
    "bad_id",
    [
        pytest.param("a" * 65, id="length-over-64"),
        pytest.param("corr\ninjection", id="control-char-newline"),
        pytest.param("corr\tabc", id="control-char-tab"),
        pytest.param("bad id!", id="charset-space-and-punct"),
        pytest.param("corr\x00abc", id="control-char-nul"),
        pytest.param("", id="empty"),
    ],
)
def test_invalid_header_replaced_with_fresh_id(
    bad_id: str, caplog: pytest.LogCaptureFixture
) -> None:
    """TM-02: invalid inbound ids are discarded; a fresh valid id is used and
    the rejected value is never echoed into logs."""
    caplog.set_level(logging.DEBUG, logger="galaxy_common.observability")

    resolved = resolve_correlation_id({CORRELATION_HEADER: bad_id})

    assert resolved is not None
    assert CORRELATION_ID_RE.match(resolved) is not None
    assert resolved != bad_id
    # The rejected value must not appear anywhere in the captured logs.
    if bad_id:
        assert bad_id not in caplog.text


@pytest.mark.parametrize(
    "bad_id",
    [
        pytest.param("corr\nabc", id="control-char-newline"),
        pytest.param("bad id!", id="charset-space-and-punct"),
        pytest.param("corr\x00abc", id="control-char-nul"),
        pytest.param("x" * 65, id="too-long"),
    ],
)
def test_resolve_correlation_value_substitutes_invalid(
    bad_id: str, caplog: pytest.LogCaptureFixture
) -> None:
    """RC-2 / m-0944 (TM-02): a correlation id carried OUTSIDE HTTP headers
    (e.g. the async command envelope's ``correlationId`` — a pass-through of
    the end caller's header) gets the same validation + substitution as the
    inbound header: a mismatch is discarded, a fresh valid id is used, and
    the rejected value is never echoed into logs."""
    caplog.set_level(logging.DEBUG, logger="galaxy_common.observability")

    resolved = resolve_correlation_value(bad_id)

    assert CORRELATION_ID_RE.match(resolved) is not None
    assert resolved != bad_id
    assert bad_id not in caplog.text


def test_resolve_correlation_value_passes_valid_and_generates_for_none() -> None:
    """A valid carried id passes through unchanged; ``None`` yields a fresh id."""
    assert resolve_correlation_value(VALID_ID) == VALID_ID
    generated = resolve_correlation_value(None)
    assert CORRELATION_ID_RE.match(generated) is not None


# --------------------------------------------------------------------------
# 2.2 — async-boundary helpers
# --------------------------------------------------------------------------


def test_stamp_restore_roundtrip() -> None:
    """A stamped payload restores the same correlation id on the other side."""
    with use_correlation(VALID_ID, order_id="ord-9"):
        stamped = stamp_async_invocation({"detail": "work"})

    assert stamped[GALAXY_CONTEXT_KEY] == {
        "correlationId": VALID_ID,
        "orderId": "ord-9",
    }
    # The original payload is not mutated.
    assert GALAXY_CONTEXT_KEY not in {"detail": "work"}

    with restore_correlation(stamped) as ctx:
        assert ctx is not None
        assert ctx.correlation_id == VALID_ID
        assert ctx.order_id == "ord-9"
        assert get_correlation() is ctx
    assert get_correlation() is None

    # No active context -> fail fast, never silently drop the trace.
    with pytest.raises(ValueError, match="correlation context"):
        stamp_async_invocation({})


def test_restore_correlation_rejects_invalid_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TM-02: invalid ids in either source are discarded; fresh id restored;
    the rejected value is not logged."""
    caplog.set_level(logging.DEBUG, logger="galaxy_common.observability")

    bad = "bad id!" * 10  # charset violation, also long

    # Async-payload shape.
    with restore_correlation({GALAXY_CONTEXT_KEY: {"correlationId": bad}}) as ctx:
        assert ctx is not None
        assert ctx.correlation_id != bad
        assert CORRELATION_ID_RE.match(ctx.correlation_id) is not None

    # CloudEvents envelope extension shape.
    with restore_correlation({"correlationid": "x" * 65}) as ctx:
        assert ctx is not None
        assert CORRELATION_ID_RE.match(ctx.correlation_id) is not None
        assert ctx.correlation_id != "x" * 65

    # Valid envelope extension is restored as-is.
    with restore_correlation({"correlationid": VALID_ID}) as ctx:
        assert ctx is not None
        assert ctx.correlation_id == VALID_ID

    # No correlation anywhere -> None.
    with restore_correlation({"other": "data"}) as ctx:
        assert ctx is None

    assert bad not in caplog.text


def test_setup_observability_masks_sensitive_extras(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """setup_observability wires the RedactionFilter: secrets never hit the log."""
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-redaction-test")
    obs = setup_observability()
    secret = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"  # 40-char secret access key

    with use_correlation("corr-redact-1"):
        obs.logger.info("downstream credential", extra={"client_secret": secret})

    out = capsys.readouterr().out
    assert secret not in out
    assert "client_secret" not in out or "REDACTED" in out


class _FakeLambdaClient:
    """Records invoke() calls; stands in for a boto3 Lambda client."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def invoke(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"StatusCode": 202}


def test_invoke_async_stamps_and_injects() -> None:
    """invoke_async stamps the payload and passes InvocationType through."""
    client = _FakeLambdaClient()
    with use_correlation(VALID_ID):
        result = invoke_async(client, "galaxy-worker", {"detail": "work"})

    assert result == {"StatusCode": 202}
    call = client.calls[0]
    assert call["FunctionName"] == "galaxy-worker"
    assert call["InvocationType"] == "Event"
    payload = json.loads(call["Payload"])
    assert payload["galaxy"]["correlationId"] == VALID_ID
    assert payload["detail"] == "work"

    # Without an active context the stamp fails fast before any invoke.
    with pytest.raises(ValueError):
        invoke_async(client, "galaxy-worker", {})
    assert len(client.calls) == 1

"""Task 2.3 tests: galaxy_mask_otel_spans — pure-function tests over fabricated
span snapshots (design › Test design hooks): each of the 10 patterns, metadata
JSON round-trip, placeholder passthrough, :// narrowing for pattern 6/8,
mask_pii=False, correlation/order/user ids never masked, and the fail-closed
raise path.
"""

import json

import pytest
from langfuse.types import (
    MaskOtelSpansParams,
    OtelSpanData,
    OtelSpanIdentifier,
)

from galaxy_agent_tracing.masking import (
    MASK_PATTERNS,
    galaxy_mask_otel_spans,
    mask_text,
)

TRACE_ID = "a" * 32
SPAN_ID = "b" * 16


def _span(attributes: dict[str, object]) -> OtelSpanData:
    return OtelSpanData(
        trace_id=TRACE_ID,
        span_id=SPAN_ID,
        parent_span_id=None,
        name="test-span",
        instrumentation_scope_name="langfuse-sdk",
        instrumentation_scope_version=None,
        attributes=attributes,  # type: ignore[arg-type]
        resource_attributes={},
    )


def _params(attributes: dict[str, object]) -> MaskOtelSpansParams:
    return MaskOtelSpansParams(
        spans={
            OtelSpanIdentifier(trace_id=TRACE_ID, span_id=SPAN_ID): _span(attributes)
        }
    )


def _masked(attributes: dict[str, object], **kwargs: object) -> dict[str, object]:
    result = galaxy_mask_otel_spans(params=_params(attributes), **kwargs)  # type: ignore[arg-type]
    assert result is not None
    patches = result.span_patches
    assert len(patches) == 1
    patch = patches[OtelSpanIdentifier(trace_id=TRACE_ID, span_id=SPAN_ID)]
    assert patch is not None
    return dict(patch.set_attributes)


# --- the 10 patterns ---------------------------------------------------------


def test_pattern_1_langfuse_public_key() -> None:
    assert (
        mask_text("key pk-lf-abc12345xyz here")
        == "key [REDACTED LANGFUSE PUBLIC KEY] here"
    )


def test_pattern_2_langfuse_secret_key() -> None:
    assert (
        mask_text("key sk-lf-abc12345xyz here")
        == "key [REDACTED LANGFUSE SECRET KEY] here"
    )


def test_pattern_3_aws_access_key_id() -> None:
    assert (
        mask_text("id AKIAABCDEFGHIJKLMNOP end")
        == "id [REDACTED AWS ACCESS KEY ID] end"
    )
    assert (
        mask_text("id ASIAABCDEFGHIJKLMNOP end")
        == "id [REDACTED AWS ACCESS KEY ID] end"
    )


def test_pattern_4_bearer_token() -> None:
    assert (
        mask_text("Authorization: Bearer abcdefghijklmnop1234==")
        == "Authorization: Bearer [REDACTED]"
    )


def test_pattern_5_keyword_embedded_secret_string() -> None:
    # TM-LF-02 extension: keyword may carry word characters before/after.
    assert (
        mask_text('"SecretString": "SuperSecret123"') == '"SecretString": "[REDACTED]"'
    )
    assert (
        mask_text("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI")
        == "AWS_SECRET_ACCESS_KEY=[REDACTED]"
    )
    assert mask_text("client_secret: abcdefgh12345") == "client_secret: [REDACTED]"


def test_pattern_6_connection_string_credential() -> None:
    assert (
        mask_text("postgres://user:secretpass@db.example.com:5432/mydb")
        == "postgres://user:[REDACTED]@db.example.com:5432/mydb"
    )
    assert (
        mask_text("amqps://admin:hunter2@mq.internal:5671/")
        == "amqps://admin:[REDACTED]@mq.internal:5671/"
    )


def test_pattern_7_pem_private_key() -> None:
    pem = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEA0123456789abcdef\n"
        "-----END RSA PRIVATE KEY-----"
    )
    assert mask_text(f"key={pem}") == "key=[REDACTED PRIVATE KEY]"


def test_pattern_8_bare_40_char_token() -> None:
    token = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"  # exactly 40 chars
    assert len(token) == 40
    assert mask_text(f"secret={token}") == "secret=[REDACTED]"


def test_pattern_8_narrowing_urls_are_skipped() -> None:
    token = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
    url = f"https://api.example.com/objects/{token}"
    # Pattern 8 is skipped for strings containing "://" (py-common TM-03
    # narrowing); connection-string credentials are pattern 6's job.
    assert mask_text(url) == url


def test_pattern_9_email_and_10_phone() -> None:
    assert mask_text("mail user@example.com now") == "mail [REDACTED EMAIL] now"
    assert mask_text("call 555-123-4567 now") == "call [REDACTED PHONE] now"


# --- gating and passthrough --------------------------------------------------


def test_mask_pii_false_skips_patterns_9_10() -> None:
    text = "mail user@example.com call 555-123-4567"
    assert mask_text(text, mask_pii=False) == text
    assert (
        mask_text(text, mask_pii=True) == "mail [REDACTED EMAIL] call [REDACTED PHONE]"
    )


def test_placeholder_passthrough() -> None:
    assert mask_text("[secret:LANGFUSE_SECRET]") == "[secret:LANGFUSE_SECRET]"
    # A placeholder-only attribute produces no patch at all.
    assert (
        galaxy_mask_otel_spans(params=_params({"input": "[secret:LANGFUSE_SECRET]"}))
        is None
    )


def test_embedded_placeholder_survives_anywhere() -> None:
    # design › Masking › "Placeholder handling" (board m-0396, decision
    # 2026-12-11): the [secret:NAME] form survives ANYWHERE in a value, not
    # only when the whole value is a placeholder — mirroring the plugin's
    # protect/restore. Pattern 5 (keyword secret) would otherwise mangle the
    # embedded placeholder into `[secret:[REDACTED]` (NAME lost).
    text = '{"output": "used [secret:LANGFUSE_SECRET_KEY] to call"}'
    assert mask_text(text) == text


def test_embedded_placeholder_alongside_real_secret() -> None:
    # Protecting the placeholder STRING exposes no value: real secrets in the
    # same value are still masked; only the placeholder survives.
    assert (
        mask_text("password=hunter2secret [secret:NAME]")
        == "password=[REDACTED] [secret:NAME]"
    )


def test_multiple_embedded_placeholders() -> None:
    text = "[secret:A] and [secret:LONG_NAME] and [secret:B]"
    assert mask_text(text) == text


def test_placeholder_with_dot_in_name_passes_through() -> None:
    # Parity with the plugin's PLACEHOLDER_RE character class
    # ([A-Za-z0-9_.-] — dots allowed in the reference name).
    assert mask_text("[secret:my.name_KEY]") == "[secret:my.name_KEY]"


def test_embedded_placeholder_in_span_produces_no_patch() -> None:
    # A value whose only "secret-shaped" content is an embedded placeholder
    # is unchanged, so no span patch is produced.
    result = galaxy_mask_otel_spans(
        params=_params({"input": '{"output": "[secret:LANGFUSE_SECRET_KEY]"}'})
    )
    assert result is None


def test_correlation_order_user_ids_never_masked() -> None:
    text = "corr-123 order po-1 user u-1 session sess-abc"
    assert mask_text(text) == text


def test_no_match_returns_none() -> None:
    result = galaxy_mask_otel_spans(params=_params({"input": "all good", "n": 42}))
    assert result is None


def test_non_string_attributes_skipped() -> None:
    out = _masked({"count": 7, "flag": True, "input": "sk-lf-abc12345xyz"})
    assert out == {"input": "[REDACTED LANGFUSE SECRET KEY]"}


# --- metadata JSON round-trip -------------------------------------------------


def test_metadata_json_round_trip() -> None:
    payload = {
        "note": "contact admin@example.com",
        "aws_secret_access_key": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "nested": {"token": "sk-lf-nested12345678"},
        "count": 3,
    }
    out = _masked({"langfuse.trace.metadata.payload": json.dumps(payload)})
    masked_raw = out["langfuse.trace.metadata.payload"]
    assert isinstance(masked_raw, str)
    masked = json.loads(masked_raw)  # re-encodes to valid JSON
    assert masked["note"] == "contact [REDACTED EMAIL]"
    assert masked["aws_secret_access_key"] == "[REDACTED]"
    assert masked["nested"]["token"] == "[REDACTED LANGFUSE SECRET KEY]"
    assert masked["count"] == 3


def test_metadata_observation_key_also_masked() -> None:
    out = _masked({"langfuse.observation.metadata.x": json.dumps("pk-lf-abc12345xyz")})
    masked_raw = out["langfuse.observation.metadata.x"]
    assert isinstance(masked_raw, str)
    assert json.loads(masked_raw) == "[REDACTED LANGFUSE PUBLIC KEY]"


def test_non_metadata_key_with_json_looking_value_is_plain_text() -> None:
    # Only langfuse.*.metadata.* keys take the JSON path; everything else is
    # masked as plain text (patterns still fire inside the string).
    out = _masked({"input": '{"note": "user@example.com"}'})
    assert json.loads(str(out["input"]))["note"] == "[REDACTED EMAIL]"


# --- fail-closed ---------------------------------------------------------------


def test_fail_closed_malformed_metadata_json_raises() -> None:
    # TM-LF-01: an internal error RAISES; the SDK drops the batch (never leak).
    with pytest.raises(json.JSONDecodeError):
        galaxy_mask_otel_spans(
            params=_params({"langfuse.trace.metadata.bad": "{not json"})
        )


# --- sparse patches -------------------------------------------------------------


def test_sparse_patches_only_for_changed_spans() -> None:
    clean = OtelSpanData(
        trace_id="c" * 32,
        span_id="d" * 16,
        parent_span_id=None,
        name="clean",
        instrumentation_scope_name="langfuse-sdk",
        instrumentation_scope_version=None,
        attributes={"input": "nothing to see"},
        resource_attributes={},
    )
    dirty = _span({"input": "sk-lf-abc12345xyz"})
    params = MaskOtelSpansParams(
        spans={
            OtelSpanIdentifier(trace_id="c" * 32, span_id="d" * 16): clean,
            OtelSpanIdentifier(trace_id=TRACE_ID, span_id=SPAN_ID): dirty,
        }
    )
    result = galaxy_mask_otel_spans(params=params)
    assert result is not None
    assert set(result.span_patches) == {
        OtelSpanIdentifier(trace_id=TRACE_ID, span_id=SPAN_ID)
    }


def test_pattern_list_is_ten_ordered_rules() -> None:
    # The shared artifact: 10 patterns in design order, names stable (the TS
    # plugin mirrors this list verbatim — task 3.2 parity tests).
    assert [p.name for p in MASK_PATTERNS] == [
        "langfuse-public-key",
        "langfuse-secret-key",
        "aws-access-key-id",
        "bearer-token",
        "keyword-secret-value",
        "connection-string-credential",
        "pem-private-key",
        "bare-secret-token",
        "email",
        "phone",
    ]
    assert [p.pii_only for p in MASK_PATTERNS] == [False] * 8 + [True, True]

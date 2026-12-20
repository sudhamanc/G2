"""Unit tests for galaxy_common.secrets (task 6.1).

Fixtures include an AWS access-key **id** and a 40-char base64 **secret access
key** (TM-03). The false-positive trade-off of the broad 40-char pattern is
asserted explicitly (documented, not silent).
"""

from __future__ import annotations

import logging

import pytest

from galaxy_common.secrets import (
    REDACTED,
    SECRET_VALUE_PATTERNS,
    RedactionFilter,
    SecretLeakError,
    assert_no_secrets,
)

# AWS access-key id (20 chars: AKIA + 16 uppercase alnum) — matches the id pattern.
ACCESS_KEY_ID = "AKIAIOSFODNN7EXAMPLE"
# AWS secret access key — exactly 40 chars of the base64 alphabet (TM-03).
SECRET_ACCESS_KEY = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
# A bearer credential — matches the Bearer pattern (prefix included).
BEARER_VALUE = "Bearer eyJhbGciOiJIUzI1NiJ9.somepayloadsig"

# Every fixture matches at least one SECRET_VALUE_PATTERNS entry, so the
# payload guard rejects each of them.
CREDENTIALS = [ACCESS_KEY_ID, SECRET_ACCESS_KEY, BEARER_VALUE]


def _captured_logger() -> tuple[logging.Logger, list[logging.LogRecord]]:
    """A logger whose handler records every emitted LogRecord (redaction on)."""
    logger = logging.getLogger("galaxy-secrets-test")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Capture()
    handler.addFilter(RedactionFilter())
    logger.addHandler(handler)
    return logger, records


def _render(record: logging.LogRecord) -> str:
    parts = [str(record.msg), " ".join(str(a) for a in (record.args or ()))]
    for attribute, value in record.__dict__.items():
        if attribute not in {"msg", "args"}:
            parts.append(f"{attribute}={value}")
    return " ".join(parts)


# --------------------------------------------------------------------------
# credential absent everywhere
# --------------------------------------------------------------------------


def test_credential_absent_everywhere() -> None:
    """No credential appears in captured log records, error bodies or events."""
    # (1) Logs: credentials carried as sensitive-keyed extras (the realistic
    # leak vector — an auth credential arrives as a sensitive header/field) are
    # masked; the raw values never reach a record.
    logger, records = _captured_logger()
    for credential in CREDENTIALS:
        logger.info("processing request", extra={"authorization": credential})
    assert records
    for record in records:
        rendered = _render(record)
        for credential in CREDENTIALS:
            assert credential not in rendered

    # (2) Error bodies: the TMF error model carries no exception/credential text.
    from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response

    _, body = tmf_error_response(TmfApiError(TmfErrorKind.VALIDATION, message=None))
    body_text = str(body)
    for credential in CREDENTIALS:
        assert credential not in body_text

    # (3) Event payloads: a payload carrying a credential is rejected (never
    # published), so it can never appear in an event.
    for credential in CREDENTIALS:
        with pytest.raises(SecretLeakError):
            assert_no_secrets({"data": {"value": credential}})


# --------------------------------------------------------------------------
# TM-03: 40-char base64 secret access key, both directions
# --------------------------------------------------------------------------


def test_secret_access_key_pattern() -> None:
    """A realistic 40-char secret raises in a payload and is masked in a log."""
    assert len(SECRET_ACCESS_KEY) == 40

    # Direction 1: in an event payload -> SecretLeakError (fail-closed).
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"event": {"credential": SECRET_ACCESS_KEY}})

    # The pattern set explicitly covers it.
    assert any(p.search(SECRET_ACCESS_KEY) for p in SECRET_VALUE_PATTERNS)

    # Direction 2: in a log record -> masked, raw value never emitted.
    logger, records = _captured_logger()
    logger.info("downstream credential", extra={"client_secret": SECRET_ACCESS_KEY})
    assert records
    for record in records:
        assert SECRET_ACCESS_KEY not in _render(record)
    # The masked placeholder is present (documented, not silent).
    assert any(REDACTED in _render(r) for r in records)


def test_false_positive_tradeoff_is_documented_not_silent() -> None:
    """The broad 40-char pattern blocks legitimate 40-char tokens too.

    This is the accepted fail-closed trade-off (HLD Risks / TM-03): a false
    positive blocks the write rather than leaking. Asserted here so the
    behaviour is explicit, not accidental.
    """
    # A non-secret but 40-char base64-alphabet token is also rejected.
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"value": "a" * 40})
    # Shorter tokens are not caught by the 40-char pattern.
    assert_no_secrets({"value": "a" * 39})


def test_url_paths_do_not_trip_the_bare_secret_pattern() -> None:
    """test-1: a response href URL is not rejected for its 40-char path run.

    The bare-40-char secret pattern cannot tell a URL path from a real secret,
    so ``assert_no_secrets`` skips that one pattern for URL strings. Every other
    pattern still fires on URLs, so real secrets are still caught.
    """
    # A URL carrying a 40-char base64 run (the href false positive) passes.
    # Before the test-1 fix this raised SecretLeakError and failed closed to 500.
    href = "https://8f2fqw6wx6.execute-api.us-east-2.amazonaws.com/" + SECRET_ACCESS_KEY
    assert_no_secrets({"href": href})

    # A relative TMF href path is also skipped: its path segments are 40-char
    # base64-alphabet runs (e.g. "api/identityAccessManagement/v1/user/new").
    assert_no_secrets(
        {"href": "/tmf-api/identityAccessManagement/v1/user/new_correlation_id"}
    )

    # A non-URL 40-char secret is still rejected (unchanged).
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"value": SECRET_ACCESS_KEY})

    # Other patterns still fire inside a URL/path: an access-key id is caught.
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"href": "https://example.com/?k=" + ACCESS_KEY_ID})
    with pytest.raises(SecretLeakError):
        assert_no_secrets(
            {"href": "/tmf-api/identityAccessManagement/v1/x?k=" + ACCESS_KEY_ID}
        )


def test_access_key_id_pattern() -> None:
    """AWS access-key ids are caught in payloads."""
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"aws": {"access_key_id": ACCESS_KEY_ID}})


def test_assert_no_secrets_passes_clean_payload() -> None:
    """A payload with no secret-shaped strings passes."""
    assert_no_secrets(
        {"eventId": "123e4567-e89b-12d3-a456-426614174000", "state": "accepted", "n": 1}
    )


def test_redaction_filter_never_raises() -> None:
    """The filter returns True and never raises, even on odd records."""
    filt = RedactionFilter()
    record = logging.LogRecord("x", logging.INFO, "p", 1, "msg", None, None)
    record.custom_field = "value"
    assert filt.filter(record) is True


# --------------------------------------------------------------------------
# m-0030/m-0031: the additive skip set for controlled catalog identifiers
# --------------------------------------------------------------------------


def test_skip_bare_token_for_controlled_identifiers() -> None:
    """A controlled identifier value (e.g. a 40-char TMF event name) is
    exempt from the bare-40-char token pattern ONLY."""
    event_name = "ProductSpecificationLifecycleChangeEvent"
    assert len(event_name) == 40
    # Without the skip set the bare pattern rejects it (default unchanged).
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"type": event_name})
    # With the skip set the exact value passes.
    assert_no_secrets({"type": event_name}, skip_bare_token_for=frozenset({event_name}))
    # A DIFFERENT 40-char run is still rejected (the skip is exact-match).
    with pytest.raises(SecretLeakError):
        assert_no_secrets(
            {"other": "a" * 40}, skip_bare_token_for=frozenset({event_name})
        )


def test_skip_set_does_not_weaken_other_patterns() -> None:
    """Every other secret pattern still applies with a skip set present."""
    skip = frozenset({"ProductSpecificationLifecycleChangeEvent"})
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"key": ACCESS_KEY_ID}, skip_bare_token_for=skip)
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"key": BEARER_VALUE}, skip_bare_token_for=skip)
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"key": SECRET_ACCESS_KEY}, skip_bare_token_for=skip)
    # A secret embedded alongside a skipped identifier is still rejected.
    with pytest.raises(SecretLeakError):
        assert_no_secrets(
            {
                "type": "ProductSpecificationLifecycleChangeEvent",
                "secret": "password=SuperSecret123!",
            },
            skip_bare_token_for=skip,
        )


def test_default_behaviour_unchanged() -> None:
    """The additive parameter defaults to empty: existing callers are
    unaffected (a bare 40-char token is still rejected)."""
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"value": "a" * 40})
    assert_no_secrets({"value": "short"})


# --------------------------------------------------------------------------
# IH-01: Secrets Manager ARNs are references, not secret values
# --------------------------------------------------------------------------

# A realistic Secrets Manager ARN whose ``secret:<name>`` segment matches the
# secret=value pattern (the IH-01 false positive that blocked every registry
# create/patch carrying a ``secretArn``).
SECRET_ARN = (
    "arn:aws:secretsmanager:us-east-2:123456789012:secret:"
    "galaxy/dev/integration-hub/registry/cosmos/callback-hmac-AbCdEf"
)


def test_secret_manager_arn_is_exempt_from_the_kv_pattern() -> None:
    """A well-formed ARN passes the payload guard (IH-01).

    The ARN is a structural *reference* — the library never stores secret
    values, only Secrets Manager ARNs — so the secret=value pattern is skipped
    for ARN strings, exactly as URLs are skipped for the bare-token pattern.
    """
    # The ARN alone passes (before the IH-01 fix this raised SecretLeakError
    # and failed closed to a 500 on every registry create/patch).
    assert_no_secrets({"secretArn": SECRET_ARN})
    # Nested in a realistic response body shape.
    assert_no_secrets(
        {
            "id": "cosmos",
            "callback": {"secretArn": SECRET_ARN},
            "auth": {"secretArn": SECRET_ARN},
        }
    )
    # Other ARN shapes pass too (no account id, non-secretsmanager service).
    assert_no_secrets({"roleArn": "arn:aws:iam::123456789012:role/galaxy-hub"})
    assert_no_secrets(
        {"functionArn": "arn:aws:lambda:us-east-2:123456789012:function:galaxy:live"}
    )


def test_arn_exemption_does_not_weaken_the_guard() -> None:
    """Real secret values are still caught despite the ARN exemption."""
    # A real secret value is not a well-formed ARN — still rejected.
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"secret": "password=SuperSecret123!"})
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"value": SECRET_ACCESS_KEY})
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"aws": {"access_key_id": ACCESS_KEY_ID}})
    # A secret smuggled *next to* an ARN is still caught: the exemption is
    # exact-string (the whole string must be an ARN).
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"note": SECRET_ARN + " password=hunter22"})
    # An ARN-looking string that is not well-formed (missing account/region
    # structure) is still subject to the pattern.
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"x": "secret:not-an-arn-at-all"})


# --------------------------------------------------------------------------
# SR-PD-1 (m-2384): SigV4-presigned S3 URLs are the accepted T-I6 bearer
# residual — the marker-gated exemption must let them through WITHOUT
# weakening any other pattern.
# --------------------------------------------------------------------------

# A realistic SigV4-presigned PUT URL as generated by boto3 with temporary STS
# credentials: X-Amz-Credential carries an ASIA… access-key id (percent-encoded
# with the scope) and X-Amz-Security-Token carries the session token. Before
# the SR-PD-1 fix these two shapes tripped the AKIA/ASIA and secret=value
# patterns and killed every upload intent in production.
PRESIGNED_PUT_URL = (
    "https://galaxy-dev-project-documents.s3.us-east-2.amazonaws.com/"
    "project-documents-staging/3f2b8c1e-9a7d-4e56-b0c1-2d4f6a8b9c0d/"
    "11112222-3333-4444-5555-666677778888"
    "?X-Amz-Algorithm=AWS4-HMAC-SHA256"
    "&X-Amz-Credential=ASIAIOSFODNN7EXAMPLE%2F20261220%2Fus-east-2%2Fs3%2Faws4_request"
    "&X-Amz-Date=20261220T120000Z"
    "&X-Amz-Expires=900"
    "&X-Amz-Security-Token=IQoJb3JpZ2luX2VjEvv//%2F%2F%2F%2F%2F%2F%2F%2F"
    "8wQEEAEIAWi8VVn4ZnQrJgK8p7Vt2mWdEi0yZ1AaBbCcDdEeFfGgHhIiJjKkLlMmNnOo"
    "PpQqRrSsTtUuVvWwXxYyZz0123456789abCdEfGhIjKlMnOpQrStUvWxYz%3D"
    "&X-Amz-SignedHeaders=host"
    "&X-Amz-Signature=304e51f9eb8f4a9d5d5f5d0a1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f"
)


def test_sigv4_presigned_url_passes_the_guard() -> None:
    """A realistic SigV4-presigned PUT URL passes the payload guard (SR-PD-1).

    The credential's ASIA… id and the session token are the ephemeral bearer
    values whose storage is the accepted T-I6 residual — before the fix the
    guard rejected them and every upload intent 500'd in production.
    """
    assert_no_secrets({"uploadUrl": PRESIGNED_PUT_URL})
    # Nested in a realistic upload-intent response body shape.
    assert_no_secrets(
        {
            "id": "3f2b8c1e-9a7d-4e56-b0c1-2d4f6a8b9c0d",
            "uploadUrl": PRESIGNED_PUT_URL,
            "stagingKey": "project-documents-staging/3f2b8c1e-…/11112222-…",
            "expiresIn": 900,
        }
    )


def test_presigned_exemption_does_not_weaken_the_guard() -> None:
    """Every other secret pattern keeps firing around the presigned exemption."""
    # A genuine AKIA key OUTSIDE a presigned URL is still caught.
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"aws": {"access_key_id": ACCESS_KEY_ID}})
    # A password=value shape is still caught.
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"note": "password=SuperSecret123!"})
    # A genuine secret smuggled into the SAME presigned URL string is still
    # caught: the scrub is parameter-scoped, not a blanket pattern skip.
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"uploadUrl": PRESIGNED_PUT_URL + "&password=hunter22"})
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"uploadUrl": PRESIGNED_PUT_URL + " AKIAIOSFODNN7EXAMPLE"})
    # The marker gates the exemption: a string carrying X-Amz-Credential but
    # NOT X-Amz-Signature= is still subject to every pattern.
    with pytest.raises(SecretLeakError):
        assert_no_secrets(
            {"x": "https://example.com/?X-Amz-Credential=ASIAIOSFODNN7EXAMPLE"}
        )
    # A bare 40-char secret access key is still caught even next to a
    # presigned URL (different field).
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"uploadUrl": PRESIGNED_PUT_URL, "extra": SECRET_ACCESS_KEY})

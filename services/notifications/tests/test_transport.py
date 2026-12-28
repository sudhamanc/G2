"""Transport tests (task 3.4 — ADR-0028; threat-model TM-1/TM-5): transport
selection, CR/LF stripping in both implementations, plain-text content type,
startup https-validation rejection, and the capture payload shape per
contract."""

from __future__ import annotations

from typing import Any

import pytest

from notifications import transport


class _FakeSesClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = False

    def send_email(self, **kwargs: Any) -> None:
        if self.fail:
            raise RuntimeError("ses down")
        self.calls.append(kwargs)


class _FakeCaptureTransport:
    def __init__(self, status: int = 201, body: str = '{"id":"x"}') -> None:
        self.status = status
        self.body = body
        self.calls: list[dict[str, Any]] = []

    def post(
        self, *, url: str, body: bytes, headers: dict[str, str]
    ) -> tuple[int, str]:
        import json

        self.calls.append({"url": url, "body": json.loads(body), "headers": headers})
        return self.status, self.body


class _FakeSecrets:
    def __init__(self, value: str = "capture-key-1") -> None:
        self.value = value
        self.calls: list[str] = []

    def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
        self.calls.append(SecretId)
        return {"SecretString": self.value}


def test_strip_crlf() -> None:
    assert transport.strip_crlf("a\r\nb\nc\r") == "abc"


def test_build_transport_selection() -> None:

    # The selection is fixed stack config — never rule/user-editable.
    import os

    os.environ["GALAXY_EMAIL_TRANSPORT"] = "ses"
    try:
        built = transport.build_transport()
        assert isinstance(built, transport.SesTransport)
    finally:
        os.environ.pop("GALAXY_EMAIL_TRANSPORT", None)
    os.environ["GALAXY_EMAIL_TRANSPORT"] = "capture"
    os.environ["GALAXY_EMAIL_CAPTURE_URL"] = "https://capture.example.internal"
    os.environ["GALAXY_EMAIL_CAPTURE_API_KEY_SECRET"] = (
        "galaxy/dev/email-capture-simulator/api-key"
    )
    try:
        built = transport.build_transport()
        assert isinstance(built, transport.CaptureTransport)
    finally:
        os.environ.pop("GALAXY_EMAIL_TRANSPORT", None)
        os.environ.pop("GALAXY_EMAIL_CAPTURE_URL", None)
        os.environ.pop("GALAXY_EMAIL_CAPTURE_API_KEY_SECRET", None)
    with pytest.raises(RuntimeError):
        transport.build_transport()  # unset → fail fast (deployment defect)
    os.environ["GALAXY_EMAIL_TRANSPORT"] = "smtp"  # not a valid value
    with pytest.raises(RuntimeError):
        transport.build_transport()
    os.environ.pop("GALAXY_EMAIL_TRANSPORT", None)


def test_capture_url_must_be_absolute_https_at_startup() -> None:
    """TM-1/ADR-0028: the URL is validated absolute-https at startup — rule
    data can never influence any outbound destination."""
    for bad in (
        "http://capture.example.internal",
        "capture.example.internal",
        "",
        "https:///path",
    ):
        with pytest.raises(ValueError):
            transport.CaptureTransport(base_url=bad, api_key_secret_name="some-secret")
    # A well-formed https URL constructs.
    transport.CaptureTransport(
        base_url="https://capture.example.internal", api_key_secret_name="s"
    )


def test_capture_requires_the_api_key_secret() -> None:
    with pytest.raises(ValueError):
        transport.CaptureTransport(
            base_url="https://capture.example.internal", api_key_secret_name=""
        )


def test_capture_payload_shape_and_api_key_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The capture payload per contract (``to``, ``from``, ``subject``,
    ``body``, ``correlationId``) + the ``X-Api-Key`` from Secrets Manager
    (the key is never an env value; never logged)."""
    from notifications import deps

    secrets = _FakeSecrets("the-capture-key")
    deps.set_secrets(secrets)
    fake = _FakeCaptureTransport()
    t = transport.CaptureTransport(
        base_url="https://capture.example.internal/",
        api_key_secret_name="galaxy/dev/email-capture-simulator/api-key",
        transport=fake,
    )
    t.send(
        to="pm-1@example.internal",
        from_address="galaxy-notifications@example.internal",
        subject="Jeopardy on order po-1",
        body="Order po-1: a plan item is in jeopardy.",
        correlation_id="corr-abc-123",
    )
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["url"] == "https://capture.example.internal/v1/emails"
    assert call["body"] == {
        "to": "pm-1@example.internal",
        "from": "galaxy-notifications@example.internal",
        "subject": "Jeopardy on order po-1",
        "body": "Order po-1: a plan item is in jeopardy.",
        "correlationId": "corr-abc-123",
    }
    assert call["headers"]["X-Api-Key"] == "the-capture-key"
    assert call["headers"]["Content-Type"] == "application/json"
    assert secrets.calls == ["galaxy/dev/email-capture-simulator/api-key"]


def test_capture_reuses_the_cached_api_key_across_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The capture API key is read once per warm transport instance (cached
    with a short TTL) — not on every email send."""
    from notifications import deps

    secrets = _FakeSecrets("the-capture-key")
    deps.set_secrets(secrets)
    fake = _FakeCaptureTransport()
    t = transport.CaptureTransport(
        base_url="https://capture.example.internal/",
        api_key_secret_name="galaxy/dev/email-capture-simulator/api-key",
        transport=fake,
    )
    for _ in range(3):
        t.send(
            to="pm-1@example.internal",
            from_address="galaxy-notifications@example.internal",
            subject="Subject",
            body="Body",
            correlation_id="corr-1",
        )
    assert len(fake.calls) == 3
    assert all(call["headers"]["X-Api-Key"] == "the-capture-key" for call in fake.calls)
    assert secrets.calls == ["galaxy/dev/email-capture-simulator/api-key"]


def test_capture_strips_crlf_from_subject_and_addresses() -> None:
    """TM-5: the strip happens in the transport for BOTH transports — a
    mis-rendered template cannot smuggle headers."""
    from notifications import deps

    deps.set_secrets(_FakeSecrets("k"))
    fake = _FakeCaptureTransport()
    t = transport.CaptureTransport(
        base_url="https://capture.example.internal",
        api_key_secret_name="s",
        transport=fake,
    )
    t.send(
        to="pm-1@evil\r.example",
        from_address="sender\r\n@evil",
        subject="Jeopardy\r\nBcc: attacker@evil",
        body="body",
        correlation_id="c",
    )
    body = fake.calls[0]["body"]
    assert body["to"] == "pm-1@evil.example"
    assert body["from"] == "sender@evil"
    assert body["subject"] == "JeopardyBcc: attacker@evil"
    assert "\r" not in str(body) and "\n" not in str(body)


def test_capture_rejection_raises_transport_error() -> None:
    """The reject-all scenario's 503 is a retryable transport failure (the
    reason carries the simulator's vendor reason, never the body)."""
    from notifications import deps

    deps.set_secrets(_FakeSecrets("k"))
    fake = _FakeCaptureTransport(
        status=503,
        body='{"code":"503","reason":"simulator scenario reject-all is active"}',
    )
    t = transport.CaptureTransport(
        base_url="https://capture.example.internal",
        api_key_secret_name="s",
        transport=fake,
    )
    with pytest.raises(transport.EmailTransportError) as excinfo:
        t.send(
            to="a@b.c", from_address="d@e.f", subject="s", body="b", correlation_id="c"
        )
    assert "reject-all" in excinfo.value.reason


def test_ses_plain_text_content_and_crlf_strip() -> None:
    """TM-5: SES content is ``Body.Text`` (plain text — no HTML path exists)
    and the subject/addresses are CR/LF-stripped before the send call."""
    client = _FakeSesClient()
    t = transport.SesTransport(
        from_address="galaxy-notifications@example.internal", client=client
    )
    t.send(
        to="pm-1\r@example.internal",
        from_address="",
        subject="Jeopardy\r\nBcc: attacker",
        body="Order po-1: jeopardy.",
        correlation_id="c",
    )
    call = client.calls[0]
    assert call["FromEmailAddress"] == "galaxy-notifications@example.internal"
    assert call["Destination"] == {"ToAddresses": ["pm-1@example.internal"]}
    content = call["Content"]["Simple"]
    # Plain text only — the Text branch, never Html.
    assert "Html" not in content
    assert content["Body"]["Text"]["Data"] == "Order po-1: jeopardy."
    assert content["Subject"]["Data"] == "JeopardyBcc: attacker"


def test_ses_failure_raises_transport_error_with_safe_reason() -> None:
    client = _FakeSesClient()
    client.fail = True
    t = transport.SesTransport(from_address="f@example.internal", client=client)
    with pytest.raises(transport.EmailTransportError) as excinfo:
        t.send(
            to="a@b.c",
            from_address="f@example.internal",
            subject="s",
            body="b",
            correlation_id="c",
        )
    # The reason names only the exception type — never credential detail.
    assert "RuntimeError" in excinfo.value.reason

"""The email transport abstraction (ADR-0028; design › Integration › Email
transport; threat-model TM-1/TM-5).

Two implementations selected by ``GALAXY_EMAIL_TRANSPORT`` — **fixed stack
configuration, never rule- or user-editable, so no SSRF surface** (rule data
can never influence any outbound destination):

- ``ses`` — SES v2 ``SendEmail`` through the consumer's execution role (no
  keys, no secret; verified sender identity ``GALAXY_EMAIL_FROM_ADDRESS``);
- ``capture`` — HTTPS POST to ``GALAXY_EMAIL_CAPTURE_URL``/v1/emails with
  the shared ``X-Api-Key`` from the Secrets Manager reference
  ``GALAXY_EMAIL_CAPTURE_API_KEY_SECRET`` (TM-1 — the capture simulator's
  endpoint is public, no VPC per §7, so it is API-key authenticated per the
  inventory simulator's precedent). The URL is validated **absolute-https at
  startup** (:class:`CaptureTransport` construction).

**Both transports (TM-5, pinned):**

- **plain-text content only** — ``Content-Type: text/plain`` semantics: the
  SES content is ``Body.Text`` (no HTML path exists) and the capture payload
  carries the plain-text body; event-derived values can never inject markup;
- **CR/LF stripped** from the rendered subject and the ``to``/``from``
  addresses before send (header-injection defense — a task title containing
  a newline must not split SES/SMTP headers; the strip happens in the
  transport implementation for **both** transports, so a mis-rendered
  template cannot smuggle headers).

Bounded in-invocation retries live in the caller (:mod:`notifications.notify`
— 3 attempts, ~1 s/2 s backoff, each recorded); this module raises
:class:`EmailTransportError` per failed attempt.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Protocol, runtime_checkable

from notifications import config, deps

__all__ = [
    "CaptureTransport",
    "EmailTransportError",
    "SesTransport",
    "build_transport",
    "strip_crlf",
]

#: The capture API's send path (contract › /v1/emails).
_CAPTURE_PATH = "/v1/emails"

#: The capture sender identity default (the fixed capture sender — the
#: contract's EmailSendRequest.from example).
_DEFAULT_CAPTURE_FROM = "galaxy-notifications@example.internal"

#: In-memory cache TTL for the capture API key (per warm transport instance):
#: avoids a Secrets Manager round-trip on every email send while still picking
#: up a rotated secret promptly.
_CAPTURE_API_KEY_TTL_S = 5 * 60


class EmailTransportError(Exception):
    """One failed send attempt — carries a safe reason (the transport error
    type + status; never the email body, never a secret)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@runtime_checkable
class EmailTransport(Protocol):
    """The transport interface (design › ADR-0028)."""

    def send(
        self,
        *,
        to: str,
        from_address: str,
        subject: str,
        body: str,
        correlation_id: str,
    ) -> None: ...


def strip_crlf(value: str) -> str:
    """Remove CR and LF (header-injection defense, TM-5 — applied to the
    rendered subject and the to/from addresses before send)."""
    return value.replace("\r", "").replace("\n", "")


class SesTransport:
    """The SES v2 transport (execution role — no keys, no secret)."""

    def __init__(self, *, from_address: str, client: Any | None = None) -> None:
        self._from = strip_crlf(from_address or _DEFAULT_CAPTURE_FROM)
        self._client = client

    def _ses_client(self) -> Any:
        if self._client is None:
            import boto3

            self._client = boto3.client("sesv2", region_name=config.aws_region())
        return self._client

    def send(
        self,
        *,
        to: str,
        from_address: str,
        subject: str,
        body: str,
        correlation_id: str,
    ) -> None:
        # TM-5: plain text (Body.Text — no HTML path) + CR/LF stripped from
        # the subject and the addresses before the send call.
        sender = strip_crlf(from_address or self._from)
        recipient = strip_crlf(to)
        clean_subject = strip_crlf(subject)
        try:
            self._ses_client().send_email(
                FromEmailAddress=sender,
                Destination={"ToAddresses": [recipient]},
                Content={
                    "Simple": {
                        "Subject": {"Data": clean_subject, "Charset": "UTF-8"},
                        "Body": {"Text": {"Data": body, "Charset": "UTF-8"}},
                    }
                },
            )
        except Exception as exc:  # noqa: BLE001 — the reason names only the
            # exception type (never the body, never credential detail).
            raise EmailTransportError(
                f"SesTransportError: {type(exc).__name__}"
            ) from None


class CaptureTransport:
    """The email-capture simulator transport (TM-1: API-key authenticated —
    the ``X-Api-Key`` from Secrets Manager; the key is read at run time and
    never logged or echoed)."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key_secret_name: str,
        from_address: str = _DEFAULT_CAPTURE_FROM,
        transport: Any | None = None,
    ) -> None:
        parts = urllib.parse.urlsplit(base_url)
        # Startup validation (design › Security): the URL must be an absolute
        # https URL from configuration — rule data can never influence it.
        if parts.scheme != "https" or not parts.hostname:
            raise ValueError("GALAXY_EMAIL_CAPTURE_URL must be an absolute https URL")
        if not api_key_secret_name:
            raise ValueError(
                "GALAXY_EMAIL_CAPTURE_API_KEY_SECRET is required when "
                "GALAXY_EMAIL_TRANSPORT=capture"
            )
        self._base = base_url.rstrip("/")
        self._secret_name = api_key_secret_name
        self._from = strip_crlf(from_address or _DEFAULT_CAPTURE_FROM)
        self._transport = transport
        self._api_key_cache: tuple[str, float] | None = None

    def _api_key(self) -> str:
        cached = self._api_key_cache
        now = time.monotonic()
        if cached is not None and cached[1] > now:
            return cached[0]
        response = deps.get_secrets().get_secret_value(SecretId=self._secret_name)
        value = str(response["SecretString"])
        self._api_key_cache = (value, now + _CAPTURE_API_KEY_TTL_S)
        return value

    def _post(self, url: str, headers: dict[str, str], body: bytes) -> tuple[int, str]:
        if self._transport is not None:
            status, raw = self._transport.post(url=url, body=body, headers=headers)
            return int(status), str(raw)
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return int(response.status), response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return int(exc.code), exc.read().decode("utf-8", errors="replace")

    def send(
        self,
        *,
        to: str,
        from_address: str,
        subject: str,
        body: str,
        correlation_id: str,
    ) -> None:
        # TM-5: plain-text payload + CR/LF stripped from the subject and the
        # addresses before send (the simulator records exactly what arrives).
        payload = {
            "to": strip_crlf(to),
            "from": strip_crlf(from_address or self._from),
            "subject": strip_crlf(subject),
            "body": body,
            "correlationId": correlation_id,
        }
        headers = {
            "Content-Type": "application/json",
            "X-Api-Key": self._api_key(),
        }
        url = f"{self._base}{_CAPTURE_PATH}"
        try:
            status, raw = self._post(url, headers, json.dumps(payload).encode("utf-8"))
        except Exception as exc:  # noqa: BLE001 — reason names only the type
            raise EmailTransportError(
                f"EmailCaptureTransportError: {type(exc).__name__}"
            ) from None
        if 200 <= status < 300:
            return
        reason = _vendor_reason(status, raw)
        raise EmailTransportError(
            f"EmailCaptureTransportError: HTTP {status}: {reason}"
        )


def _vendor_reason(status: int, raw: str) -> str:
    """The simulator's vendor-style error reason (never the body content)."""
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return f"HTTP {status}"
    if isinstance(parsed, dict):
        reason = parsed.get("reason")
        if isinstance(reason, str) and reason:
            return reason[:200]
    return f"HTTP {status}"


def build_transport() -> EmailTransport:
    """Build the configured transport (fail fast on a missing/invalid
    ``GALAXY_EMAIL_TRANSPORT`` — the stack always sets it; a missing env is
    a deployment defect that must surface at cold start)."""
    kind = config.email_transport()
    if kind == "ses":
        return SesTransport(from_address=config.email_from_address())
    if kind == "capture":
        return CaptureTransport(
            base_url=config.email_capture_url(),
            api_key_secret_name=config.email_capture_api_key_secret(),
            from_address=config.email_from_address() or _DEFAULT_CAPTURE_FROM,
        )
    raise RuntimeError(
        "GALAXY_EMAIL_TRANSPORT must be 'ses' or 'capture' (fixed stack "
        "configuration — ADR-0028)"
    )

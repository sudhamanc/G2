"""The four plug-in transports behind one interface (design §3.5; task 5.2).

One interface, four plug-ins — selection is **data**
(``operation.transport`` + ``operation.completion``), no code change per
system:

- **``rest-sync``** (``completion: sync``): call → map response →
  ``completed``;
- **``rest-callback``** (``completion: callback``): call → target returns the
  external ref (``externalRefPath``) → ``accepted``; completion arrives at
  the receiver (§4);
- **``rest-poll``** (``completion: poll``): dispatch is a
  ``rest-callback``-style call returning ``accepted``; the status query runs
  in the poll handler (§4.6);
- **``queue``** (``operation.transport: queue``): the mapped payload (with
  ``systemId``/``operation``/``correlationId``/``idempotencyKey``) is
  delivered to the entry's ``queue`` destination — SQS ``SendMessage``
  (externalRef = ``MessageId``) or EventBridge ``PutEvents`` (externalRef =
  event id, ``detailType`` from config) → ``accepted``. Destinations are the
  save-time-validated ``galaxy-*`` patterns only (F-02).

All ``rest-*`` calls run through the SSRF pinning transport (§5) with the
entry's timeouts; registry credentials are fetched from Secrets Manager
**inside the call** (never logged); the forwarded ``Idempotency-Key`` +
``X-Correlation-Id`` ride every request; **at most one immediate connection
retry** (connect phase only — the shared rule; the caller's durable step
owns all further retries).
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from botocore.exceptions import ClientError

from integration_hub import deps
from integration_hub.domain import (
    ConnectorError,
    ErrorCode,
    classify_http_status,
)
from integration_hub.ssrf import PinnedHttpClient, SsrfBlockedError

__all__ = [
    "QueueTransport",
    "RestTransport",
    "Transport",
    "TransportOutcome",
    "TransportRequest",
    "derive_queue_url",
    "resolve_auth_headers",
    "select_transport",
]

#: AWS SDK throttling codes (queue transport → ``target-429``, retryable).
_THROTTLE_CODES = frozenset(
    {
        "ThrottlingException",
        "Throttling",
        "RequestThrottledException",
        "TooManyRequestsException",
        "ProvisionedThroughputExceededException",
        "SlowDown",
    }
)

_SQS_ARN_RE = re.compile(
    r"^arn:aws:sqs:(?P<region>[a-z0-9-]+):(?P<account>[0-9]{12}):(?P<name>.+)$"
)


@dataclass(frozen=True)
class TransportRequest:
    """One outbound call (design §3.5 TransportRequest)."""

    system_id: str
    operation: str
    method: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes | None = None
    connect_timeout_s: float = 3.0
    read_timeout_s: float = 15.0
    auth: dict[str, Any] = field(default_factory=dict)
    idempotency_key: str = ""
    correlation_id: str = ""


@dataclass(frozen=True)
class TransportOutcome:
    """The transport's classified outcome (design §3.5 TransportOutcome)."""

    status: Literal["completed", "accepted", "failed"]
    http_status: int | None = None
    body: Any = None
    external_ref: str | None = None
    error: ConnectorError | None = None


class Transport(Protocol):
    """One outbound call. Implementations never retry beyond the shared
    one-immediate-connection-retry rule; they classify, not decide."""

    name: str

    def execute(self, req: TransportRequest) -> TransportOutcome: ...


# --------------------------------------------------------------------------
# Credentials (Secrets Manager inside the call — never logged)
# --------------------------------------------------------------------------


def _secret_value(arn: str) -> Any:
    """Fetch a registry secret's value (JSON when parsable, else the raw
    string). The value never reaches a log or an error message."""
    response = deps.get_secrets_client().get_secret_value(SecretId=arn)
    raw = response.get("SecretString", "")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def resolve_auth_headers(
    auth: dict[str, Any],
    *,
    http_client: PinnedHttpClient,
) -> dict[str, str]:
    """Resolve the entry's auth config to request headers.

    ``none`` → no headers; ``api-key`` → the secret value in
    ``headerName``; ``basic`` → ``Authorization: Basic``;
    ``oauth2-client-credentials`` → a client-credentials token fetched from
    the entry's ``tokenUrl`` **through the SSRF guard** (F-04: the endpoint
    is pinned to the registered host at save time and re-checked per call by
    the guard itself).
    """
    auth_type = auth.get("type", "none")
    if auth_type == "none":
        return {}
    if auth_type == "api-key":
        secret = _secret_value(str(auth["secretArn"]))
        value = secret.get("key") if isinstance(secret, dict) else secret
        return {str(auth["headerName"]): str(value)}
    if auth_type == "basic":
        secret = _secret_value(str(auth["secretArn"]))
        if isinstance(secret, dict):
            credentials = f"{secret.get('username', '')}:{secret.get('password', '')}"
        else:
            credentials = f"basic:{secret}"
        token = base64.b64encode(credentials.encode("utf-8")).decode("ascii")
        return {"Authorization": f"Basic {token}"}
    if auth_type == "oauth2-client-credentials":
        secret = _secret_value(str(auth["secretArn"]))
        client_id = secret.get("clientId", "") if isinstance(secret, dict) else ""
        client_secret = (
            secret.get("clientSecret", "") if isinstance(secret, dict) else str(secret)
        )
        form = {
            "grant_type": "client_credentials",
            "client_id": str(client_id),
            "client_secret": str(client_secret),
        }
        scopes = auth.get("scopes")
        if scopes:
            form["scope"] = " ".join(str(scope) for scope in scopes)
        import urllib.parse

        body = urllib.parse.urlencode(form).encode("utf-8")
        response = http_client.request(
            "POST",
            str(auth["tokenUrl"]),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=body,
        )
        if not 200 <= response.status < 300:
            raise ConnectionError("token endpoint rejected the client credentials")
        token_body = json.loads(response.body.decode("utf-8"))
        access_token = token_body.get("access_token")
        if not access_token:
            raise ConnectionError("token endpoint returned no access token")
        return {"Authorization": f"Bearer {access_token}"}
    raise ValueError(f"unsupported auth type: {auth_type}")


# --------------------------------------------------------------------------
# REST transports (rest-sync / rest-callback / rest-poll dispatch)
# --------------------------------------------------------------------------


class RestTransport:
    """The ``rest-*`` transports: one SSRF-guarded call, classified outcome."""

    name = "rest"

    def __init__(self, *, http_client: PinnedHttpClient | None = None) -> None:
        self._http = http_client or PinnedHttpClient(resolver=deps.get_resolver())

    def execute(self, req: TransportRequest) -> TransportOutcome:
        try:
            auth_headers = resolve_auth_headers(req.auth, http_client=self._http)
        except SsrfBlockedError as exc:
            return _outcome_from_ssrf(exc)
        except (ConnectionError, OSError, ValueError, json.JSONDecodeError):
            # Credential-resolution failure (incl. a rejected token fetch):
            # a connect-phase-class failure — retryable, never leaks detail.
            return TransportOutcome(
                status="failed",
                error=ConnectorError(
                    retryable=True,
                    code=ErrorCode.CONNECTION_ERROR.value,
                    message="credential resolution failed",
                ),
            )
        headers = {**req.headers, **auth_headers}
        if req.idempotency_key:
            headers["Idempotency-Key"] = req.idempotency_key
        if req.correlation_id:
            headers["X-Correlation-Id"] = req.correlation_id
        try:
            response = self._http.request(
                req.method,
                req.url,
                headers=headers,
                body=req.body,
                connect_timeout_s=req.connect_timeout_s,
                read_timeout_s=req.read_timeout_s,
            )
        except SsrfBlockedError as exc:
            return _outcome_from_ssrf(exc)
        except TimeoutError:
            return TransportOutcome(
                status="failed",
                error=ConnectorError(
                    retryable=True,
                    code=ErrorCode.TARGET_TIMEOUT.value,
                    message="target read timeout",
                ),
            )
        except (ConnectionError, OSError):
            return TransportOutcome(
                status="failed",
                error=ConnectorError(
                    retryable=True,
                    code=ErrorCode.CONNECTION_ERROR.value,
                    message="connection failed after one retry",
                ),
            )
        if not 200 <= response.status < 300:
            classified = classify_http_status(response.status)
            # Carry the target's HTTP status on the failed outcome so the
            # invoke pipeline can log it distinctly (threat-model-2: a
            # credential-misconfig 401/403 must be alertable). The target's
            # response body is never carried or logged.
            return TransportOutcome(
                status="failed", http_status=response.status, error=classified.error
            )
        try:
            body: Any = (
                json.loads(response.body.decode("utf-8")) if response.body else None
            )
        except json.JSONDecodeError:
            body = None
        return TransportOutcome(
            status="completed", http_status=response.status, body=body
        )


def _outcome_from_ssrf(exc: SsrfBlockedError) -> TransportOutcome:
    return TransportOutcome(
        status="failed",
        error=ConnectorError(
            retryable=False, code=ErrorCode.SSRF_BLOCKED.value, message=exc.reason
        ),
    )


# --------------------------------------------------------------------------
# Queue transport
# --------------------------------------------------------------------------


def derive_queue_url(destination: str) -> str:
    """Derive the SQS queue URL from the validated queue ARN (F-02: the hub
    derives the URL — a queue URL destination is rejected at save time)."""
    match = _SQS_ARN_RE.match(destination)
    if match is None:
        raise ValueError("destination is not a queue ARN")
    return (
        f"https://sqs.{match.group('region')}.amazonaws.com/"
        f"{match.group('account')}/{match.group('name')}"
    )


class QueueTransport:
    """The ``queue`` transport: SQS ``SendMessage`` or EventBridge
    ``PutEvents`` on the save-time-validated ``galaxy-*`` destination."""

    name = "queue"

    def __init__(
        self,
        *,
        queue_config: dict[str, Any],
        sqs_client: Any | None = None,
        events_client: Any | None = None,
    ) -> None:
        self._queue_config = queue_config
        self._sqs = sqs_client
        self._events = events_client

    def execute(self, req: TransportRequest) -> TransportOutcome:
        envelope = {
            "systemId": req.system_id,
            "operation": req.operation,
            "correlationId": req.correlation_id,
            "idempotencyKey": req.idempotency_key,
            "payload": json.loads(req.body.decode("utf-8")) if req.body else None,
        }
        return execute_queue(
            queue_config=self._queue_config,
            envelope=envelope,
            sqs_client=self._sqs,
            events_client=self._events,
        )


def execute_queue(
    *,
    queue_config: dict[str, Any],
    envelope: dict[str, Any],
    sqs_client: Any | None = None,
    events_client: Any | None = None,
) -> TransportOutcome:
    """Deliver the mapped payload (with the correlation envelope) to the
    entry's queue destination; ``accepted`` with the transport message id as
    the external ref."""
    destination = str(queue_config.get("destination", ""))
    queue_type = queue_config.get("type")
    try:
        if queue_type == "sqs":
            client = sqs_client or deps.get_sqs_client()
            response = client.send_message(
                QueueUrl=derive_queue_url(destination),
                MessageBody=json.dumps(envelope),
            )
            return TransportOutcome(
                status="accepted", external_ref=str(response["MessageId"])
            )
        if queue_type == "eventbridge":
            client = events_client or deps.get_events_client()
            response = client.put_events(
                Entries=[
                    {
                        "EventBusName": destination,
                        "DetailType": str(
                            queue_config.get("detailType", "galaxy.hub.dispatch")
                        ),
                        "Source": "galaxy.integration-hub",
                        "Detail": json.dumps(envelope),
                    }
                ]
            )
            if response.get("FailedEntryCount"):
                return TransportOutcome(
                    status="failed",
                    error=ConnectorError(
                        retryable=True,
                        code=ErrorCode.CONNECTION_ERROR.value,
                        message="eventbridge rejected the event",
                    ),
                )
            entries = response.get("Entries") or [{}]
            return TransportOutcome(
                status="accepted", external_ref=str(entries[0].get("EventId", ""))
            )
        return TransportOutcome(
            status="failed",
            error=ConnectorError(
                retryable=False,
                code=ErrorCode.UNKNOWN_OPERATION.value,
                message="unsupported queue type",
            ),
        )
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in _THROTTLE_CODES:
            return TransportOutcome(
                status="failed",
                error=ConnectorError(
                    retryable=True,
                    code=ErrorCode.TARGET_429.value,
                    message="queue destination throttled the call",
                ),
            )
        return TransportOutcome(
            status="failed",
            error=ConnectorError(
                retryable=True,
                code=ErrorCode.CONNECTION_ERROR.value,
                message="queue delivery failed",
            ),
        )


def select_transport(
    operation: dict[str, Any], *, queue_config: dict[str, Any] | None = None
) -> Transport:
    """Transport selection is **data**: ``operation.transport`` picks the
    implementation (design §3.5)."""
    if operation.get("transport") == "queue":
        return QueueTransport(queue_config=queue_config or {})
    return RestTransport()

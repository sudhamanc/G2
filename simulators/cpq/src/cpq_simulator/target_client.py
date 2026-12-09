"""The sync target client and the async channel send (design §5.1, §5.3).

**Sync path.** The client appends the fixed TMF630 paths
``/tmf-api/productOrderingManagement/v5/productOrder`` (order) and
``/tmf-api/productOrderingManagement/v5/cancelProductOrder`` (cancellation) to
the configured **base** URL, sends ``Idempotency-Key`` + ``externalId`` + the
M2M Bearer + ``X-Correlation-Id``, and re-runs :func:`url_guard.validate_target_url`
on **every** submission (TM-CPQ-01 / board m-0172 — DNS can change between the
config write and the submission).

**Redirects are never followed** (TM-CPQ-01): a 3xx response surfaces as an
:class:`urllib.error.HTTPError` instead of being followed, so a (compromised or
malicious) target cannot redirect the simulator's POST — which carries the M2M
Bearer — to another host. The residual DNS-rebinding window (the client
resolves again at connect time) is recorded as accepted for this admin-only
surface.

**Async path.** SQS ``SendMessage`` (body = the ProductOrder JSON; attributes
``externalId``, ``Idempotency-Key``, ``X-Correlation-Id``) or EventBridge
``PutEvents`` (``DetailType cpq-simulator.ProductOrderSubmission``). The value
is consumed by the AWS SDK, never as a raw HTTP endpoint (T-5). **No outbox or
event write anywhere in the path** (D10) — these are delivery transports, not
hub events.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from cpq_simulator import deps
from cpq_simulator.url_guard import validate_target_url

__all__ = [
    "CANCEL_PRODUCT_ORDER_PATH",
    "PRODUCT_ORDER_PATH",
    "TargetCallError",
    "TargetClient",
    "TargetResponse",
    "send_async",
]

#: The fixed TMF630 resource paths appended to the configured base URL
#: (design §5.1 — the change-9 repoint is a base-URL change only).
PRODUCT_ORDER_PATH = "/tmf-api/productOrderingManagement/v5/productOrder"
CANCEL_PRODUCT_ORDER_PATH = "/tmf-api/productOrderingManagement/v5/cancelProductOrder"

#: The EventBridge DetailType for the async channel (a delivery transport,
#: not a hub event — D10).
EVENTBRIDGE_DETAIL_TYPE = "cpq-simulator.ProductOrderSubmission"


class TargetCallError(Exception):
    """A timeout or connection error on a target call (retryable, design §3.3).

    The message names only the exception type — never the request (which
    carries the M2M Bearer) or the response body.
    """


@dataclass(frozen=True)
class TargetResponse:
    """The target's response: status + parsed body (JSON when possible)."""

    status: int
    body: Any


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """TM-CPQ-01: never follow a redirect — a 3xx surfaces as an HTTPError."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def _parse_body(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return raw.decode("utf-8", errors="replace")


class TargetClient:
    """The sync order-intake client (injectable opener + token provider)."""

    def __init__(
        self,
        *,
        token_provider: Any | None = None,
        opener: Any | None = None,
    ) -> None:
        self._token_provider = token_provider
        self._opener = (
            opener if opener is not None else urllib.request.build_opener(_NoRedirect)
        )

    # -- public surface ---------------------------------------------------------

    def post_product_order(
        self,
        base_url: str,
        *,
        body: dict[str, Any],
        external_id: str,
        idempotency_key: str,
        correlation_id: str,
        timeout_s: float,
    ) -> TargetResponse:
        """POST the ProductOrder to ``<base_url>`` + the TMF630 path."""
        return self._post(
            base_url.rstrip("/") + PRODUCT_ORDER_PATH,
            body=body,
            external_id=external_id,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            timeout_s=timeout_s,
        )

    def post_cancel_product_order(
        self,
        base_url: str,
        *,
        body: dict[str, Any],
        external_id: str,
        idempotency_key: str,
        correlation_id: str,
        timeout_s: float,
    ) -> TargetResponse:
        """POST the CancelProductOrder to ``<base_url>`` + the TMF630 path."""
        return self._post(
            base_url.rstrip("/") + CANCEL_PRODUCT_ORDER_PATH,
            body=body,
            external_id=external_id,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            timeout_s=timeout_s,
        )

    # -- internals ---------------------------------------------------------------

    def _post(
        self,
        url: str,
        *,
        body: dict[str, Any],
        external_id: str,
        idempotency_key: str,
        correlation_id: str,
        timeout_s: float,
    ) -> TargetResponse:
        # TM-CPQ-01: re-run the SSRF guard on every submission — DNS can
        # change between the config write and now.
        validate_target_url(url)
        # The token provider runs OUTSIDE the try below on purpose (RC-3): a
        # token-exchange outage raises m2m.TokenUnavailableError (a
        # dependency outage), which propagates to the submission path — it
        # finalises the record as failed and maps to 503 ServiceUnavailable.
        # It is never swallowed as a retryable TargetCallError.
        token = self._token_provider() if self._token_provider is not None else ""
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
                "Idempotency-Key": idempotency_key,
                "X-External-Id": external_id,
                "X-Correlation-Id": correlation_id,
            },
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=timeout_s) as response:
                return TargetResponse(
                    int(response.status), _parse_body(response.read())
                )
        except urllib.error.HTTPError as exc:
            # Includes 3xx (redirects are never followed — TM-CPQ-01) and the
            # target's 4xx/5xx verdicts. The body is the target's reply.
            raw = exc.read() if hasattr(exc, "read") else b""
            return TargetResponse(int(exc.code), _parse_body(raw))
        except (TimeoutError, OSError, urllib.error.URLError) as exc:
            # Timeouts and connection errors are retryable (design §3.3); the
            # message names only the exception type (never the request).
            raise TargetCallError(f"target call failed: {type(exc).__name__}") from None


def _bus_name_from_arn(arn: str) -> str:
    """``arn:aws:events:<region>:<account>:event-bus/<name>`` → ``<name>``."""
    return arn.rsplit("/", 1)[-1]


def send_async(
    channel: dict[str, Any],
    *,
    body: dict[str, Any],
    external_id: str,
    idempotency_key: str,
    correlation_id: str,
) -> dict[str, Any]:
    """Send the order over the configured async channel (design §5.3).

    Returns the ``AsyncAcceptance`` record (``channel``, ``accepted``,
    ``messageId``, ``acceptedAt``). Raises the SDK's error on failure — the
    submission path records it as ``status: failed``.
    """
    kind = str(channel["kind"])
    target = str(channel["target"])
    if kind == "sqs":
        response: dict[str, Any] = deps.get_sqs().send_message(
            QueueUrl=target,
            MessageBody=json.dumps(body),
            MessageAttributes={
                "externalId": {"DataType": "String", "StringValue": external_id},
                "Idempotency-Key": {
                    "DataType": "String",
                    "StringValue": idempotency_key,
                },
                "X-Correlation-Id": {
                    "DataType": "String",
                    "StringValue": correlation_id,
                },
            },
        )
        return {
            "channel": "sqs",
            "accepted": True,
            "messageId": str(response.get("MessageId", "")),
            "acceptedAt": _now_iso(),
        }
    response = deps.get_events().put_events(
        Entries=[
            {
                "DetailType": EVENTBRIDGE_DETAIL_TYPE,
                "Detail": json.dumps(
                    {
                        "productOrder": body,
                        "externalId": external_id,
                        "idempotencyKey": idempotency_key,
                        "correlationId": correlation_id,
                    }
                ),
                "EventBusName": _bus_name_from_arn(target),
            }
        ]
    )
    entries = response.get("Entries", [])
    event_id = str(entries[0].get("EventId", "")) if entries else ""
    return {
        "channel": "eventbridge",
        "accepted": True,
        "messageId": event_id,
        "acceptedAt": _now_iso(),
    }


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

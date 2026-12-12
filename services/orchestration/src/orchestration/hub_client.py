"""The integration-hub client seam (design › Integration).

All plan-item system calls go through the hub — orchestration never calls an
external system directly. ``/invoke`` (sync, callback and durable modes) and
``/poll`` (the polling fallback), authenticated with orchestration's M2M
client (the ``hub_caller`` row, ``mode='durable'``). The base URL is fixed
stack configuration (``GALAXY_HUB_URL``) — never derived from request data (no
SSRF surface).

**The wire shapes are the hub's contract** (``contracts/openapi/
integration-hub.yaml`` › the GALAXY_HUB_SEAM commands): every business outcome
is a ``200`` envelope ``{status, externalRef?, data?, error?}`` — a ``failed``
outcome is a business result, never an HTTP error. An HTTP 5xx / unreachable
hub maps to a **retryable** ``failed`` (the caller's layered retry owns it).

**Timeouts:** connect 2 s per call; read 5 s for ``/poll`` and a longer
**20 s read budget for the durable ``/invoke`` path** (m-1273): the cold
invoke chain spans several Lambdas (hub router → invoke → stub → receiver,
observed 6.66–14.5 s cold) and the hub's own target-read budget defaults to
15 s, so a 5 s read timeout made every cold invoke fail — and the retry
layer's first attempts failed the same way while the chain stayed cold.
20 s absorbs the cold chain with headroom and stays far inside the durable
step budget (execution timeout ≤ 1800 s; retry intervals ≥ 30 s). No retries
in the request path (retry ownership is layered — durable step retries, SQS
redelivery, fallout).
"""

from __future__ import annotations

import http.client
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

__all__ = [
    "HubClient",
    "HubError",
    "HubInvokeResult",
    "HubPollResult",
    "HubTransport",
]

logger = logging.getLogger(__name__)

_CONNECT_TIMEOUT_S = 2.0
_READ_TIMEOUT_S = 5.0
#: The durable ``/invoke`` read budget (m-1273): the cold chain spans several
#: Lambdas (hub router → invoke → stub → receiver; observed 6.66–14.5 s cold)
#: and the hub's own target-read budget defaults to 15 s — a 5 s read timeout
#: failed every cold invoke (and the retry layer's attempts while the chain
#: stayed cold). 20 s absorbs the cold chain with headroom, far inside the
#: durable step budget (execution timeout ≤ 1800 s; retry intervals ≥ 30 s).
_INVOKE_READ_TIMEOUT_S = 20.0
_MAX_RESPONSE_BYTES = 1024 * 1024


@dataclass(frozen=True)
class HubError:
    """The hub's classified error (``{retryable, code, message}``)."""

    retryable: bool
    code: str | None
    message: str


@dataclass(frozen=True)
class HubInvokeResult:
    """The ``/invoke`` outcome: ``completed`` (sync), ``accepted`` (callback/
    poll — the wait follows) or ``failed`` (a business failure; ``error``
    carries the retryability)."""

    status: str
    external_ref: str | None
    data: dict[str, Any] | None
    error: HubError | None


@dataclass(frozen=True)
class HubPollResult:
    """The ``/poll`` outcome: ``confirmed`` (done), ``pending`` (keep
    polling) or ``failed``."""

    status: str
    data: dict[str, Any] | None
    error: HubError | None


class HubTransport(Protocol):
    """The HTTP surface :class:`HubClient` uses (injectable for tests).

    ``read_timeout_s`` is the per-call read budget (the transport applies it
    to the response wait and the body read; ``None`` = the transport's own
    default)."""

    def request(
        self,
        *,
        method: str,
        path: str,
        headers: dict[str, str],
        body: str | None = None,
        read_timeout_s: float | None = None,
    ) -> tuple[int, bytes]: ...


class HubClient:
    """The bounded hub seam client (``/invoke`` + ``/poll``)."""

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Any | None = None,
        transport: HubTransport | None = None,
        invoke_read_timeout_s: float | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("https", "http") or not parts.hostname:
            raise ValueError("GALAXY_HUB_URL must be an absolute http(s) URL")
        self._secure = parts.scheme == "https"
        self._host = parts.hostname
        self._port = parts.port or (443 if self._secure else 80)
        self._base_path = parts.path.rstrip("/")
        self._token_provider = token_provider
        #: The per-call read budgets: the durable invoke path carries the
        #: longer cold-chain budget (m-1273), poll the short one.
        self._read_timeout_s = _READ_TIMEOUT_S
        self._invoke_read_timeout_s = (
            _INVOKE_READ_TIMEOUT_S
            if invoke_read_timeout_s is None
            else invoke_read_timeout_s
        )
        self._transport: HubTransport = (
            transport
            if transport is not None
            else _BoundedTransport(
                host=self._host,
                port=self._port,
                secure=self._secure,
                connect_timeout_s=_CONNECT_TIMEOUT_S,
                read_timeout_s=_READ_TIMEOUT_S,
                max_bytes=_MAX_RESPONSE_BYTES,
            )
        )

    def invoke(
        self,
        *,
        system_id: str,
        operation: str,
        payload: dict[str, Any],
        idempotency_key: str,
        correlation_id: str,
        callback_id: str | None = None,
    ) -> HubInvokeResult:
        """``POST /invoke`` — the system call. ``callback_id`` is honored only
        for a ``durable``-mode caller (the hub records the correlation before
        returning and completes the wait on the system callback, ADR-0017)."""
        body: dict[str, Any] = {
            "systemId": system_id,
            "operation": operation,
            "payload": payload,
            "idempotencyKey": idempotency_key,
            "correlationId": correlation_id,
        }
        if callback_id is not None:
            body["callbackId"] = callback_id
        raw = self._post("/invoke", body, self._invoke_read_timeout_s)
        if raw is None:
            return HubInvokeResult(
                status="failed",
                external_ref=None,
                data=None,
                error=HubError(
                    retryable=True, code="hub-unavailable", message="hub unreachable"
                ),
            )
        status = str(raw.get("status", "failed"))
        if status not in ("completed", "accepted", "failed"):
            status = "failed"
        external_ref = raw.get("externalRef")
        data = raw.get("data")
        return HubInvokeResult(
            status=status,
            external_ref=str(external_ref) if external_ref else None,
            data=data if isinstance(data, dict) else None,
            error=_error_of(raw.get("error")),
        )

    def poll(
        self,
        *,
        system_id: str,
        operation: str,
        external_ref: str,
        correlation_id: str,
    ) -> HubPollResult:
        """``POST /poll`` — the polling fallback. A target fault during poll is
        ``pending`` (non-destructive), never ``failed``."""
        raw = self._post(
            "/poll",
            {
                "systemId": system_id,
                "operation": operation,
                "externalRef": external_ref,
                "correlationId": correlation_id,
            },
            self._read_timeout_s,
        )
        if raw is None:
            return HubPollResult(status="pending", data=None, error=None)
        status = str(raw.get("status", "pending"))
        if status not in ("confirmed", "pending", "failed"):
            status = "pending"
        data = raw.get("data")
        return HubPollResult(
            status=status,
            data=data if isinstance(data, dict) else None,
            error=_error_of(raw.get("error")),
        )

    # -- shared request path ------------------------------------------------

    def _post(
        self, path: str, body: dict[str, Any], read_timeout_s: float
    ) -> dict[str, Any] | None:
        """POST and parse the 200 envelope; ``None`` on a transport/5xx fault
        (the caller maps it to a retryable failure / pending)."""
        token = (
            self._token_provider()
            if self._token_provider is not None
            else _default_token_provider()()
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            status, raw = self._transport.request(
                method="POST",
                path=f"{self._base_path}{path}",
                headers=headers,
                body=json.dumps(body),
                read_timeout_s=read_timeout_s,
            )
        except Exception as exc:  # noqa: BLE001 — a transport fault is a
            # retryable failure / pending; the error names only the type.
            logger.warning(
                "hub %s transport failed", path, extra={"failure": type(exc).__name__}
            )
            return None
        if status != 200:
            logger.warning("hub %s returned %s", path, status)
            return None
        try:
            parsed: Any = json.loads(raw)
        except (ValueError, TypeError):
            logger.warning("hub %s returned a malformed body", path)
            return None
        return parsed if isinstance(parsed, dict) else None


def _error_of(raw: Any) -> HubError | None:
    if not isinstance(raw, dict):
        return None
    code = raw.get("code")
    return HubError(
        retryable=bool(raw.get("retryable", False)),
        code=str(code) if isinstance(code, str) else None,
        message=str(raw.get("message", "")),
    )


def _default_token_provider() -> Any:
    """The component's M2M token (one client, three audiences — D14)."""
    from orchestration import m2m

    return m2m.m2m_token_provider()


class _BoundedTransport:
    """The default ``http.client`` transport (connect 2 s, bounded response,
    no retries). The per-call ``read_timeout_s`` governs the response wait and
    the body read (m-1273): the cold invoke chain spans several Lambdas, so
    the header wait must carry the read budget — the connect timeout applies
    to the TCP connect only."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        secure: bool,
        connect_timeout_s: float,
        read_timeout_s: float,
        max_bytes: int,
    ) -> None:
        self._host = host
        self._port = port
        self._secure = secure
        self._connect = connect_timeout_s
        self._read = read_timeout_s
        self._max = max_bytes

    def request(
        self,
        *,
        method: str,
        path: str,
        headers: dict[str, str],
        body: str | None = None,
        read_timeout_s: float | None = None,
    ) -> tuple[int, bytes]:
        read = self._read if read_timeout_s is None else read_timeout_s
        cls = (
            http.client.HTTPSConnection if self._secure else http.client.HTTPConnection
        )
        conn = cls(self._host, self._port, timeout=self._connect)
        try:
            conn.request(method, path, body=body, headers=headers)
            # The response-header wait is part of the READ budget (m-1273):
            # the cold chain (hub router → invoke → stub → receiver) takes
            # seconds before the first byte, and the connect timeout would
            # otherwise cut it at 2 s.
            if conn.sock is not None:
                conn.sock.settimeout(read)
            response = conn.getresponse()
            status = response.status
            if status != 200:
                return status, b""
            deadline = time.monotonic() + read
            chunks: list[bytes] = []
            size = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                if conn.sock is not None:
                    conn.sock.settimeout(remaining)
                chunk = response.read(65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > self._max:
                    raise ValueError("response too large")
                chunks.append(chunk)
            return status, b"".join(chunks)
        finally:
            conn.close()

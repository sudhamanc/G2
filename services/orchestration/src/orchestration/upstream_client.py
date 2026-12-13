"""The upstream clients (service-ordering / product-ordering).

Reads the current service order / product order (the event is a trigger, not
a data source — ADR-0015) and sends fulfillment reports (``firstActivity``,
``workComplete``, ``workPartial``, ``workFailed``, ``workMustStop``,
``assessmentComplete``, ``cancellationConfirmed``) with per-item ``pastPONR``
facts, keyed ``<planId>-<signal>-<generation>``. A ``409`` from the owning
component is logged and retried via redelivery, never fatal (the report never
moves an order against its state machine — D9). Named-Client Cedar grants
(TM-ORCH-05).

Two clients share one bounded transport/token/request path:

* :class:`ServiceOrderingClient` — ``GET /serviceOrder/{id}`` (the plan
  builder and the amendment handler read it) and
  ``POST /serviceOrder/{id}/fulfillmentStatusReport``;
* :class:`ProductOrderingClient` — ``GET /productOrder/{id}`` (the revision
  branch resolves the supplements reference) and
  ``POST /productOrder/{id}/fulfillmentStatusReport``.

The base URL is fixed stack configuration — never derived from request data
(no SSRF surface). **Timeouts:** connect 2 s / read **20 s** per call
(m-1353 — the m-1255/226305b1 cold-chain budget; the header wait carries
it), no retries in the request path (retry ownership is layered). **503 mapping:**
connection error, timeout, 5xx or an unexpected status (including 401/403 —
our own token misconfiguration) → ``503 DependencyUnavailable``; a dependency
**404** is *not* an outage → ``404``. A report **409** raises
:class:`ReportRejected` (retryable via redelivery — the coordinator releases
the dedupe claim and fails the batch item).
"""

from __future__ import annotations

import http.client
import json
import logging
import time
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "ProductOrderingClient",
    "ReportRejected",
    "ServiceOrderingClient",
    "ServiceOrderingTransport",
]

logger = logging.getLogger(__name__)

_CONNECT_TIMEOUT_S = 2.0
#: The cold-chain read budget (m-1353; the m-1255/226305b1 hub_client
#: precedent): a cold upstream chain (API GW → cold Lambda init ~1.4 s →
#: DSQL connect → processing) exceeds the old 5 s budget, so the first
#: plan-build read after idle timed out and the coordinator fell back to
#: SQS redelivery (10+ min to build). 20 s absorbs the cold chain with
#: headroom, far inside the coordinator's retry cadence. The header wait
#: carries this budget too (the connect timeout applies to the TCP connect
#: only — see ``_BoundedTransport.request``).
_READ_TIMEOUT_S = 20.0
_MAX_RESPONSE_BYTES = 1024 * 1024


class ReportRejected(Exception):
    """The owning component rejected a fulfillment report with a **409** —
    its state machine disallows the mapped transition right now (e.g. the
    order is ``held``). Retryable via SQS redelivery, never fatal (design ›
    Upstream reporting › 409/held retry policy): the coordinator releases the
    dedupe claim and fails the batch item so the message redelivers."""


class ServiceOrderingTransport(Protocol):
    """The HTTP surface the upstream clients use (injectable for tests)."""

    def request(
        self,
        *,
        method: str,
        path: str,
        headers: dict[str, str],
        body: str | None = None,
    ) -> tuple[int, bytes]: ...


class _BaseUpstreamClient:
    """The shared bounded transport / token / request path."""

    #: The resource segment each client's reads/reports address.
    _resource: str = ""

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Any | None = None,
        transport: ServiceOrderingTransport | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("https", "http") or not parts.hostname:
            raise ValueError(
                "the upstream API base URL must be an absolute http(s) URL"
            )
        self._secure = parts.scheme == "https"
        self._host = parts.hostname
        self._port = parts.port or (443 if self._secure else 80)
        self._base_path = parts.path.rstrip("/")
        self._token_provider = token_provider
        self._transport: ServiceOrderingTransport = (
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

    # -- reads ---------------------------------------------------------------

    def get_order(self, order_id: str) -> dict[str, Any]:
        """The current order (post-revision state when a revision has been
        applied — the amendment handler reads it after the notification)."""
        encoded = quote(order_id, safe="")
        status, body = self._request(
            method="GET",
            path=f"/{self._resource}/{encoded}",
            payload=None,
            what=self._resource,
        )
        if status == 404:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"{self._resource} '{order_id}' does not exist",
            )
        if status != 200:
            self._raise_for_status(status, what=self._resource)
        return self._parse(body, what=self._resource)

    # -- reports -------------------------------------------------------------

    def report_fulfillment_status(
        self,
        order_id: str,
        *,
        signal: str,
        items: list[dict[str, Any]] | None = None,
        idempotency_key: str,
    ) -> None:
        """Deliver one fulfillment status report (the Galaxy extension
        ``POST /<resource>/{id}/fulfillmentStatusReport``) with the required
        ``Idempotency-Key`` (a redelivered report replays the original
        result). Per-item ``items`` carry the ``pastPONR`` facts. A **409**
        raises :class:`ReportRejected` (retryable); a **404** is a permanent
        ``404``; any other non-2xx is an outage (``503``)."""
        payload: dict[str, Any] = {"signal": signal}
        if items:
            payload["items"] = items
        encoded = quote(order_id, safe="")
        status, _ = self._request(
            method="POST",
            path=f"/{self._resource}/{encoded}/fulfillmentStatusReport",
            payload=json.dumps(payload),
            what="fulfillment status report",
            extra_headers={"Idempotency-Key": idempotency_key},
        )
        if 200 <= status < 300:
            return
        if status == 409:
            raise ReportRejected(
                f"{self._resource} '{order_id}' rejected the '{signal}' report "
                "(409 — its state machine disallows the transition now)"
            )
        if status == 404:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"{self._resource} '{order_id}' does not exist",
            )
        self._raise_for_status(status, what="fulfillment status report")

    # -- shared request path ------------------------------------------------

    def _request(
        self,
        *,
        method: str,
        path: str,
        payload: str | None,
        what: str,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        token = (
            self._token_provider()
            if self._token_provider is not None
            else _default_token_provider()()
        )
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)
        try:
            return self._transport.request(
                method=method,
                path=f"{self._base_path}{path}",
                headers=headers,
                body=payload,
            )
        except Exception as exc:  # noqa: BLE001 — any transport error is an
            # outage: the error names only the exception type.
            logger.warning(
                "%s %s failed",
                self._resource,
                what,
                extra={"failure": type(exc).__name__},
            )
            raise _unavailable() from None

    @staticmethod
    def _raise_for_status(status: int, *, what: str) -> None:
        logger.warning(
            "%s %s failed", "upstream", what, extra={"upstream_status": status // 100}
        )
        raise _unavailable()

    @staticmethod
    def _parse(body: bytes, *, what: str) -> dict[str, Any]:
        try:
            data: Any = json.loads(body)
            if not isinstance(data, dict):
                raise TypeError("body is not a JSON object")
        except (ValueError, TypeError) as exc:
            logger.warning("upstream returned a malformed %s body", what)
            raise _unavailable() from exc
        return data


class ServiceOrderingClient(_BaseUpstreamClient):
    """The bounded service-ordering read/report client."""

    _resource = "serviceOrder"

    def get_service_order(self, service_order_id: str) -> dict[str, Any]:
        """The current service order (post-revision state when a revision has
        been applied — the amendment handler reads it after the
        notification)."""
        return self.get_order(service_order_id)


class ProductOrderingClient(_BaseUpstreamClient):
    """The bounded product-ordering read/report client (the revision branch
    resolves the supplements reference; reports roll up to the product
    order)."""

    _resource = "productOrder"

    def get_product_order(self, product_order_id: str) -> dict[str, Any]:
        """The current product order (the revised order when the event is a
        revision — it carries the ``orderRelationship`` supplements
        reference)."""
        return self.get_order(product_order_id)


def _unavailable() -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="DependencyUnavailable",
        message="An upstream ordering component is unavailable; retry the trigger",
    )


class _BoundedTransport:
    """The default ``http.client`` transport (connect 2 s, bounded response,
    no retries). The read budget governs the response-HEADER wait and the
    body read (m-1353, the 226305b1 precedent): a cold upstream chain takes
    seconds before the first byte, so the connect timeout would otherwise
    cut the header wait at 2 s."""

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
    ) -> tuple[int, bytes]:
        cls = (
            http.client.HTTPSConnection if self._secure else http.client.HTTPConnection
        )
        conn = cls(self._host, self._port, timeout=self._connect)
        try:
            conn.request(method, path, body=body, headers=headers)
            # The response-header wait is part of the READ budget (m-1353):
            # a cold chain (API GW → cold Lambda init → DSQL connect →
            # processing) takes seconds before the first byte, and the
            # connect timeout would otherwise cut it at 2 s.
            if conn.sock is not None:
                conn.sock.settimeout(self._read)
            response = conn.getresponse()
            status = response.status
            if status != 200:
                return status, b""
            deadline = time.monotonic() + self._read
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


def _default_token_provider() -> Any:
    """The component's M2M token (one client, three audiences — D14)."""
    from orchestration import m2m

    return m2m.m2m_token_provider()

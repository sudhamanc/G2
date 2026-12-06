"""Bounded HTTP client for product-catalog specification lookups (ADR-0005, TM-SC-3).

The service forwards the **caller's own bearer token** to product-catalog (catalog
reads are authorization-neutral; the token only proves the caller is signed in).
Because it is a secret held in memory for one request, this module is written so
that it can never leak:

* the base URL is fixed configuration — never derived from request data;
* the product specification id must be a **canonical UUID** (rejected *without*
  an upstream call otherwise) and is percent-encoded into the path;
* stdlib ``http.client`` only: 1 s connect / 3 s total, **no retry, no redirects**,
  responses capped at 1 MiB;
* every failure is mapped to a fixed TMF error whose message names only the
  upstream *status class*, and is raised ``from None`` so no exception chain can
  carry request headers; logs record the failure class and status, never headers.

Mapping: ``200`` → parse; ``404`` → ``400 UnknownReference``; everything else
(5xx, 3xx, 401/403, timeout, transport/DNS/TLS error, malformed or oversize body)
→ ``503 UpstreamUnavailable``.
"""

from __future__ import annotations

import http.client
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from galaxy_common.tmf import TmfApiError, TmfErrorKind

from service_catalog.common import canonical_uuid, unknown_reference

__all__ = [
    "MAX_RESPONSE_BYTES",
    "ProductCatalogClient",
    "ProductCatalogPort",
    "ProductSpecView",
]

logger = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 1024 * 1024
_CONNECT_TIMEOUT_S = 1.0
_TOTAL_TIMEOUT_S = 3.0
_STATES = ("draft", "test", "active", "retired")
_ROLES = ("CFS", "RFS")


@dataclass(frozen=True)
class ProductSpecView:
    """What the rule logic needs from a product specification version."""

    id: str
    lifecycle_status: str
    #: characteristic name → valueType
    characteristics: dict[str, str] = field(default_factory=dict)
    #: ``(service specification id, role)`` pairs; set semantics (duplicates tolerated)
    service_links: tuple[tuple[str, str], ...] = ()


class ProductCatalogPort(Protocol):
    def get_product_spec(
        self,
        spec_id: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ProductSpecView: ...


def _unavailable(detail: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="UpstreamUnavailable",
        message=f"product-catalog is unavailable ({detail})",
    )


def _bad_header(value: str) -> bool:
    return any(ch in value for ch in "\r\n\x00")


type ConnectionFactory = Callable[[str, int, float], http.client.HTTPConnection]


class ProductCatalogClient:
    """``GET {base}/productSpecification/{id}`` with the forwarded bearer token."""

    def __init__(
        self,
        base_url: str,
        *,
        total_timeout_s: float = _TOTAL_TIMEOUT_S,
        connect_timeout_s: float = _CONNECT_TIMEOUT_S,
        max_bytes: int = MAX_RESPONSE_BYTES,
        allow_http: bool = False,
        connection_factory: ConnectionFactory | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("https", "http") or not parts.hostname:
            raise ValueError(
                "GALAXY_PRODUCT_CATALOG_URL must be an absolute http(s) URL"
            )
        if parts.scheme == "http" and not allow_http:
            raise ValueError("GALAXY_PRODUCT_CATALOG_URL must use https")
        self._secure = parts.scheme == "https"
        self._host = parts.hostname
        self._port = parts.port or (443 if self._secure else 80)
        self._base_path = parts.path.rstrip("/")
        self._total = total_timeout_s
        self._connect = connect_timeout_s
        self._max = max_bytes
        self._factory = connection_factory

    def _connection(self) -> http.client.HTTPConnection:
        if self._factory is not None:
            return self._factory(self._host, self._port, self._connect)
        cls = (
            http.client.HTTPSConnection if self._secure else http.client.HTTPConnection
        )
        return cls(self._host, self._port, timeout=self._connect)

    def get_product_spec(
        self,
        spec_id: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ProductSpecView:
        canonical = canonical_uuid(spec_id)
        if canonical is None:
            # No upstream call: excludes '.', '..', '%', '/' path tricks (TM-SC-3).
            raise unknown_reference(
                "productSpecificationVersionId must be a UUID of an existing product specification version"
            )
        headers = {"Authorization": authorization, "Accept": "application/json"}
        if correlation_id:
            headers["X-Correlation-Id"] = correlation_id
        if traceparent:
            headers["traceparent"] = traceparent
        if any(_bad_header(v) for v in headers.values()):
            raise _unavailable("invalid request header")
        path = f"{self._base_path}/productSpecification/{quote(canonical, safe='')}"
        status, body = self._fetch(path, headers)
        if status == 404:
            raise unknown_reference(
                f"Product specification version {canonical} not found"
            )
        if status != 200:
            logger.warning(
                "product-catalog lookup failed", extra={"upstream_status": status}
            )
            raise _unavailable(f"upstream status {status // 100}xx")
        return self._parse(canonical, body)

    # -- transport ------------------------------------------------------------

    def _fetch(self, path: str, headers: dict[str, str]) -> tuple[int, bytes]:
        """One bounded GET. Failures are raised *outside* the ``except`` blocks so no
        exception context (which could carry request headers) is ever attached."""
        failure: str
        try:
            return self._fetch_once(path, headers)
        except TmfApiError:
            raise
        except TimeoutError:
            logger.warning("product-catalog lookup timed out")
            failure = "timed out"
        except Exception as exc:  # noqa: BLE001 - any transport/DNS/TLS/protocol error -> 503
            logger.warning(
                "product-catalog lookup failed", extra={"failure": type(exc).__name__}
            )
            failure = "unreachable"
        raise _unavailable(failure)

    def _fetch_once(self, path: str, headers: dict[str, str]) -> tuple[int, bytes]:
        deadline = time.monotonic() + self._total
        conn = self._connection()
        try:
            conn.connect()
            self._set_timeout(conn, deadline)
            conn.request("GET", path, headers=headers)
            self._set_timeout(conn, deadline)
            response = conn.getresponse()
            status = response.status
            if status != 200:
                return status, b""
            chunks: list[bytes] = []
            size = 0
            while True:
                self._set_timeout(conn, deadline)
                chunk = response.read(65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > self._max:
                    logger.warning("product-catalog response too large")
                    raise _unavailable("response too large")
                chunks.append(chunk)
            return status, b"".join(chunks)
        finally:
            conn.close()

    @staticmethod
    def _set_timeout(conn: http.client.HTTPConnection, deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        if conn.sock is not None:
            conn.sock.settimeout(remaining)

    # -- parsing --------------------------------------------------------------

    @staticmethod
    def _parse(requested_id: str, body: bytes) -> ProductSpecView:
        try:
            view = ProductCatalogClient._build_view(requested_id, body)
        except (ValueError, KeyError, TypeError, AttributeError):
            view = None
        if view is None:
            logger.warning("product-catalog returned a malformed body")
            raise _unavailable("malformed response")
        return view

    @staticmethod
    def _build_view(requested_id: str, body: bytes) -> ProductSpecView:
        data: Any = json.loads(body)
        if not isinstance(data, dict):
            raise TypeError
        state = data["lifecycleStatus"]
        if state not in _STATES:
            raise ValueError
        characteristics = {
            str(c["name"]): str(c["valueType"])
            for c in data.get("characteristics") or []
        }
        links: list[tuple[str, str]] = []
        for link in data.get("serviceLinks") or []:
            role = link["role"]
            if role not in _ROLES:
                raise ValueError
            ref = link["serviceSpecification"].get("id")
            if isinstance(ref, str):
                links.append((canonical_uuid(ref) or ref, role))
        return ProductSpecView(
            id=requested_id,
            lifecycle_status=str(state),
            characteristics=characteristics,
            service_links=tuple(dict.fromkeys(links)),
        )

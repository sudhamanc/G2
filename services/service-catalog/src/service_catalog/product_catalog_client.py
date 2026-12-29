"""Bounded HTTP client for product-catalog specification lookups (ADR-0005, TM-SC-3).

The service forwards the **caller's own bearer token** to product-catalog (catalog
reads are authorization-neutral; the token only proves the caller is signed in).
Because it is a secret held in memory for one request, this module is written so
that it can never leak:

* the base URL is fixed configuration — never derived from request data;
* the product specification id must be a **canonical UUID** (rejected *without*
  an upstream call otherwise) and is percent-encoded into the path;
* stdlib ``http.client`` only: 1 s connect / 10 s total, **no retry, no redirects**,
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
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from galaxy_common.tmf import TmfApiError, TmfErrorKind

from service_catalog.common import canonical_uuid, unknown_reference

__all__ = [
    "MAX_RESPONSE_BYTES",
    "ModifierDeclarationView",
    "ProductCatalogClient",
    "ProductCatalogPort",
    "ProductSpecView",
]

logger = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 1024 * 1024
_CONNECT_TIMEOUT_S = 1.0
#: A service that has been idle needs over 3 s for its first response.
_TOTAL_TIMEOUT_S = 10.0
_STATES = ("draft", "test", "active", "retired")
_ROLES = ("CFS", "RFS")
#: The guard collection read (design › Integration): ≤ 10 pages of 100 items.
_PAGE_LIMIT = 100
_MAX_PAGES = 10
_ARCHETYPE_CODE_RE = re.compile(r"[a-z][a-z0-9-]{0,63}")


@dataclass(frozen=True)
class ModifierDeclarationView:
    """One modifier declaration on a product specification version.

    An enumerated declaration carries ``value``; the integer (quantity/seat)
    declaration carries ``minimum`` and ``maximum``. Missing or unrecognized
    declaration fields parse to ``None`` (defensive view of legacy rows).
    """

    modifier: str
    value: str | None = None
    minimum: int | None = None
    maximum: int | None = None


@dataclass(frozen=True)
class ProductSpecView:
    """What the rule logic needs from a product specification version."""

    id: str
    lifecycle_status: str
    #: characteristic name → valueType
    characteristics: dict[str, str] = field(default_factory=dict)
    #: ``(service specification id, role)`` pairs; set semantics (duplicates tolerated)
    service_links: tuple[tuple[str, str], ...] = ()
    #: declared archetype code (``None`` for a legacy row without a declaration)
    archetype: str | None = None
    #: declared modifiers (empty for a legacy row without a declaration)
    modifiers: tuple[ModifierDeclarationView, ...] = ()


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


def _str_or_none(value: object) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _int_or_none(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _header_int(value: str | None) -> int | None:
    """Strict non-negative decimal integer header, else ``None``."""
    if value is None:
        return None
    text = value.strip()
    if not text or not text.isascii() or not text.isdigit():
        return None
    return int(text)


def _parse_archetype(raw: object) -> str | None:
    return _str_or_none(raw)


def _parse_modifiers(raw: object) -> tuple[ModifierDeclarationView, ...]:
    """Parse declared modifiers defensively; unknown entries are ignored."""
    if not isinstance(raw, list):
        return ()
    parsed: list[ModifierDeclarationView] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        code = _str_or_none(entry.get("modifier"))
        if code is None:
            continue
        parsed.append(
            ModifierDeclarationView(
                modifier=code,
                value=_str_or_none(entry.get("value")),
                minimum=_int_or_none(entry.get("minimum")),
                maximum=_int_or_none(entry.get("maximum")),
            )
        )
    return tuple(parsed)


@dataclass(frozen=True)
class _Fetched:
    status: int
    body: bytes
    total_count: str | None = None
    result_count: str | None = None


type ConnectionFactory = Callable[[str, int, float], http.client.HTTPConnection]


class ProductCatalogClient:
    """Bounded reads of product-catalog with the forwarded bearer token."""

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
        headers = self._headers(authorization, correlation_id, traceparent)
        path = f"{self._base_path}/productSpecification/{quote(canonical, safe='')}"
        fetched = self._fetch(path, headers, time.monotonic() + self._total)
        if fetched.status == 404:
            raise unknown_reference(
                f"Product specification version {canonical} not found"
            )
        if fetched.status != 200:
            logger.warning(
                "product-catalog lookup failed",
                extra={"upstream_status": fetched.status},
            )
            raise _unavailable(f"upstream status {fetched.status // 100}xx")
        return self._parse(canonical, fetched.body)

    def list_active_product_specs(
        self,
        *,
        archetype: str | None,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> tuple[ProductSpecView, ...]:
        """Active product specification declarations across every environment.

        Paged under one shared deadline and the 10-page budget; the collection is
        returned only when exhausted (``remaining == 0``). A partial collection is
        never returned: any failure maps to ``503 UpstreamUnavailable`` naming
        product-catalog (threat-model T-13 / F-2).
        """
        if archetype is not None and not _ARCHETYPE_CODE_RE.fullmatch(archetype):
            raise _unavailable("invalid archetype filter")
        headers = self._headers(authorization, correlation_id, traceparent)
        deadline = time.monotonic() + self._total
        collected: list[ProductSpecView] = []
        expected_total: int | None = None
        for _ in range(_MAX_PAGES):
            path = self._collection_path(archetype, len(collected))
            fetched = self._fetch(path, headers, deadline)
            if fetched.status != 200:
                logger.warning(
                    "product-catalog collection lookup failed",
                    extra={"upstream_status": fetched.status},
                )
                raise _unavailable(f"upstream status {fetched.status // 100}xx")
            page = self._parse_collection(fetched.body)
            total = _header_int(fetched.total_count)
            result_count = _header_int(fetched.result_count)
            if total is None or result_count is None or result_count != len(page):
                raise _unavailable("inconsistent collection paging")
            if expected_total is None:
                expected_total = total
            elif total != expected_total:
                raise _unavailable("inconsistent collection paging")
            collected.extend(page)
            remaining = total - len(collected)
            if remaining < 0:
                raise _unavailable("inconsistent collection paging")
            if remaining == 0:
                return tuple(collected)
            if not page:
                raise _unavailable("incomplete collection")
        raise _unavailable("collection not exhausted within page budget")

    def _headers(
        self,
        authorization: str,
        correlation_id: str | None,
        traceparent: str | None,
    ) -> dict[str, str]:
        headers = {"Authorization": authorization, "Accept": "application/json"}
        if correlation_id:
            headers["X-Correlation-Id"] = correlation_id
        if traceparent:
            headers["traceparent"] = traceparent
        if any(_bad_header(v) for v in headers.values()):
            raise _unavailable("invalid request header")
        return headers

    def _collection_path(self, archetype: str | None, offset: int) -> str:
        query = [
            "lifecycleStatus=active",
            f"limit={_PAGE_LIMIT}",
            f"offset={offset}",
            "fields=archetype,modifiers",
        ]
        if archetype is not None:
            query.append(f"archetype={quote(archetype, safe='')}")
        return f"{self._base_path}/productSpecification?{'&'.join(query)}"

    # -- transport ------------------------------------------------------------

    def _fetch(self, path: str, headers: dict[str, str], deadline: float) -> _Fetched:
        """One bounded GET. Failures are raised *outside* the ``except`` blocks so no
        exception context (which could carry request headers) is ever attached."""
        failure: str
        try:
            return self._fetch_once(path, headers, deadline)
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

    def _fetch_once(
        self, path: str, headers: dict[str, str], deadline: float
    ) -> _Fetched:
        conn = self._connection()
        try:
            conn.connect()
            self._set_timeout(conn, deadline)
            conn.request("GET", path, headers=headers)
            self._set_timeout(conn, deadline)
            response = conn.getresponse()
            status = response.status
            if status != 200:
                return _Fetched(status=status, body=b"")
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
            return _Fetched(
                status=status,
                body=b"".join(chunks),
                total_count=response.getheader("X-Total-Count"),
                result_count=response.getheader("X-Result-Count"),
            )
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
            view: ProductSpecView | None = ProductCatalogClient._build_view(
                requested_id, body
            )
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
        return ProductCatalogClient._parse_item(requested_id, data)

    @staticmethod
    def _parse_item(spec_id: str, data: Mapping[str, Any]) -> ProductSpecView:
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
            id=spec_id,
            lifecycle_status=str(state),
            characteristics=characteristics,
            service_links=tuple(dict.fromkeys(links)),
            archetype=_parse_archetype(data.get("archetype")),
            modifiers=_parse_modifiers(data.get("modifiers")),
        )

    @staticmethod
    def _parse_collection(body: bytes) -> tuple[ProductSpecView, ...]:
        try:
            views: tuple[ProductSpecView, ...] | None = (
                ProductCatalogClient._build_collection(body)
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            views = None
        if views is None:
            logger.warning("product-catalog returned a malformed collection body")
            raise _unavailable("malformed response")
        return views

    @staticmethod
    def _build_collection(body: bytes) -> tuple[ProductSpecView, ...]:
        data: Any = json.loads(body)
        if not isinstance(data, list):
            raise TypeError
        views: list[ProductSpecView] = []
        for item in data:
            if not isinstance(item, dict):
                raise TypeError
            spec_id = canonical_uuid(item.get("id"))
            if spec_id is None:
                raise ValueError
            views.append(ProductCatalogClient._parse_item(spec_id, item))
        return tuple(views)

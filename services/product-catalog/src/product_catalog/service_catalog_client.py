"""Bounded HTTP client for the service-catalog archetype/modifier registry.

The reverse catalog edge (ADR-0035) reads registry definitions from
``service-catalog`` with the **caller's own bearer token** forwarded. The base
URL is deployment-fixed and resolved at runtime from the SSM parameter named by
``GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER``; before it is used or cached it
must pass the pinned API Gateway allowlist (F-4): ``https``, no userinfo/query/
fragment, port absent or 443, the ``execute-api`` host for ``us-east-2`` and the
exact v5 service-catalog base path. Anything else fails closed as
``503 UpstreamUnavailable`` naming the archetype and modifier registry with no
outbound request.

The transport is stdlib ``http.client``: 1 s connect / 10 s total, 1 MiB cap,
no redirects, no retries, header sanitisation, canonical code validation before
URL construction. Every failure is mapped to a fixed TMF 503 whose message
names only the registry and status class; the bearer token is never logged,
echoed or attached as an exception context (failures are raised ``from None``).
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "BASE_PATH",
    "CONNECT_TIMEOUT_S",
    "ENDPOINT_PARAMETER_ENV",
    "MAX_RESPONSE_BYTES",
    "TOTAL_TIMEOUT_S",
    "ArchetypeView",
    "ModifierView",
    "ServiceCatalogClient",
    "ServiceCatalogPort",
    "reset_endpoint_cache",
]

logger = logging.getLogger(__name__)

#: Environment variable naming the SSM parameter that holds the API base URL.
ENDPOINT_PARAMETER_ENV = "GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER"

#: The service-catalog HTTP API base path (contract › servers).
BASE_PATH = "/tmf-api/serviceCatalogManagement/v5"

#: Response cap per GET (1 MiB).
MAX_RESPONSE_BYTES = 1024 * 1024
CONNECT_TIMEOUT_S = 1.0
#: A service that has been idle needs over 3 s for its first response.
TOTAL_TIMEOUT_S = 10.0

#: The pinned deployment-fixed API Gateway host (us-east-2) and base path.
_ALLOWED_HOST = re.compile(r"[a-z0-9]+\.execute-api\.us-east-2\.amazonaws\.com")
#: Stable lower-kebab archetype code (validated before URL construction).
_CODE_PATTERN = re.compile(r"[a-z][a-z0-9-]{0,63}")

_REGISTRY_NAME = "archetype and modifier registry"


@dataclass(frozen=True)
class ArchetypeView:
    """The registry fields product-catalog declaration validation needs."""

    code: str
    status: str
    applicable_modifiers: tuple[str, ...]
    ponr_milestone: str


@dataclass(frozen=True)
class ModifierView:
    """A modifier definition parsed from the registry's active modifier list."""

    code: str
    status: str
    value_type: str
    allowed_values: tuple[str, ...] = ()
    minimum: int | None = None
    maximum: int | None = None


class ServiceCatalogPort(Protocol):
    def get_archetype(
        self,
        code: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ArchetypeView | None: ...

    def list_active_modifiers(
        self,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> tuple[ModifierView, ...]: ...


def _unavailable(detail: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="UpstreamUnavailable",
        message=f"the {_REGISTRY_NAME} is unavailable ({detail})",
    )


def _bad_header(value: str) -> bool:
    return any(ch in value for ch in "\r\n\x00")


@dataclass(frozen=True)
class _Endpoint:
    host: str
    base_path: str


#: The validated endpoint for this execution environment (set only after the
#: allowlist check passes; a rejected URL is never cached).
_VALIDATED_ENDPOINT: _Endpoint | None = None


def reset_endpoint_cache() -> None:
    """Clear the per-execution-environment endpoint cache (tests)."""
    global _VALIDATED_ENDPOINT
    _VALIDATED_ENDPOINT = None


type ParameterResolver = Callable[[str], str]
type ConnectionFactory = Callable[[str, int, float], http.client.HTTPConnection]


def _validate_endpoint_url(url: str) -> _Endpoint | None:
    """Return the validated endpoint, or ``None`` when outside the allowlist."""
    if not isinstance(url, str) or not url:
        return None
    if not url.startswith("https://"):
        return None
    if any(ch.isspace() or ord(ch) < 0x20 or ch == "\x7f" for ch in url):
        return None
    if any(ch in url for ch in "?#@\\"):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "https":
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.query or parts.fragment:
        return None
    netloc = parts.netloc
    host = netloc
    if ":" in netloc:
        host, _, port_text = netloc.partition(":")
        if port_text != "443":
            return None
    if not _ALLOWED_HOST.fullmatch(host):
        return None
    if parts.path != BASE_PATH:
        return None
    return _Endpoint(host=host, base_path=BASE_PATH)


def _default_parameter_resolver(parameter_name: str) -> str:
    import boto3

    ssm = boto3.client("ssm", region_name="us-east-2")
    response = ssm.get_parameter(Name=parameter_name, WithDecryption=False)
    parameter = response.get("Parameter")
    if not isinstance(parameter, dict):
        raise TypeError("parameter value missing")
    value = parameter.get("Value")
    if not isinstance(value, str):
        raise TypeError("parameter value missing")
    return value


def _resolve_endpoint(parameter_resolver: ParameterResolver | None) -> _Endpoint:
    global _VALIDATED_ENDPOINT
    if _VALIDATED_ENDPOINT is not None:
        return _VALIDATED_ENDPOINT
    parameter_name = os.environ.get(ENDPOINT_PARAMETER_ENV, "").strip()
    if not parameter_name:
        raise _unavailable("endpoint parameter is not configured")
    resolver = (
        parameter_resolver
        if parameter_resolver is not None
        else _default_parameter_resolver
    )
    try:
        value = resolver(parameter_name)
    except TimeoutError:
        logger.warning("service-catalog endpoint parameter lookup timed out")
        raise _unavailable("endpoint parameter timed out") from None
    except Exception as exc:  # noqa: BLE001 - any lookup error fails closed
        logger.warning(
            "service-catalog endpoint parameter lookup failed",
            extra={"failure": type(exc).__name__},
        )
        raise _unavailable("endpoint parameter is unavailable") from None
    if not isinstance(value, str) or not value.strip():
        raise _unavailable("endpoint parameter is empty")
    endpoint = _validate_endpoint_url(value)
    if endpoint is None:
        raise _unavailable("endpoint is outside the allowlist")
    _VALIDATED_ENDPOINT = endpoint
    return endpoint


class ServiceCatalogClient:
    """Bounded reads against the archetype/modifier registry."""

    def __init__(
        self,
        *,
        parameter_resolver: ParameterResolver | None = None,
        connection_factory: ConnectionFactory | None = None,
        connect_timeout_s: float = CONNECT_TIMEOUT_S,
        total_timeout_s: float = TOTAL_TIMEOUT_S,
        max_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        self._parameter_resolver = parameter_resolver
        self._factory = connection_factory
        self._connect = connect_timeout_s
        self._total = total_timeout_s
        self._max = max_bytes

    def get_archetype(
        self,
        code: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ArchetypeView | None:
        if not isinstance(code, str) or not _CODE_PATTERN.fullmatch(code):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="archetype code must match ^[a-z][a-z0-9-]{0,63}$",
            )
        endpoint = _resolve_endpoint(self._parameter_resolver)
        headers = self._headers(authorization, correlation_id, traceparent)
        path = f"{endpoint.base_path}/archetype?code={quote(code, safe='')}&limit=1"
        body = self._lookup(endpoint, path, headers)
        items = _parse_collection(body)
        try:
            views = [_build_archetype(item) for item in items]
        except (ValueError, TypeError, KeyError):
            logger.warning("archetype and modifier registry returned a malformed body")
            raise _unavailable("malformed response") from None
        for view in views:
            if view.code == code:
                return view
        return None

    def list_active_modifiers(
        self,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> tuple[ModifierView, ...]:
        endpoint = _resolve_endpoint(self._parameter_resolver)
        headers = self._headers(authorization, correlation_id, traceparent)
        path = f"{endpoint.base_path}/modifier?status=active&limit=1000"
        body = self._lookup(endpoint, path, headers)
        items = _parse_collection(body)
        try:
            return tuple(_build_modifier(item) for item in items)
        except (ValueError, TypeError, KeyError):
            logger.warning("archetype and modifier registry returned a malformed body")
            raise _unavailable("malformed response") from None

    def _lookup(self, endpoint: _Endpoint, path: str, headers: dict[str, str]) -> bytes:
        status, body = self._fetch(endpoint, path, headers)
        if status != 200:
            logger.warning(
                "service-catalog registry lookup failed",
                extra={"upstream_status": status},
            )
            raise _unavailable(f"upstream status {status // 100}xx")
        return body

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

    def _connection(self, host: str) -> http.client.HTTPConnection:
        if self._factory is not None:
            return self._factory(host, 443, self._connect)
        return http.client.HTTPSConnection(host, 443, timeout=self._connect)

    def _fetch(
        self, endpoint: _Endpoint, path: str, headers: dict[str, str]
    ) -> tuple[int, bytes]:
        """One bounded GET. Failures are raised *outside* the ``except`` blocks so
        no exception context (which could carry request headers) is attached."""
        failure: str
        try:
            return self._fetch_once(endpoint, path, headers)
        except TmfApiError:
            raise
        except TimeoutError:
            logger.warning("archetype and modifier registry request timed out")
            failure = "timed out"
        except Exception as exc:  # noqa: BLE001 - any transport/DNS/TLS error -> 503
            logger.warning(
                "archetype and modifier registry request failed",
                extra={"failure": type(exc).__name__},
            )
            failure = "unreachable"
        raise _unavailable(failure) from None

    def _fetch_once(
        self, endpoint: _Endpoint, path: str, headers: dict[str, str]
    ) -> tuple[int, bytes]:
        deadline = time.monotonic() + self._total
        conn = self._connection(endpoint.host)
        try:
            conn.connect()
            self._set_timeout(conn, deadline)
            conn.request("GET", path, headers=headers)
            self._set_timeout(conn, deadline)
            response = conn.getresponse()
            status = int(response.status)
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
                    logger.warning("archetype and modifier registry response too large")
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


def _parse_collection(body: bytes) -> list[dict[str, Any]]:
    try:
        data: Any = json.loads(body)
        if not isinstance(data, list):
            raise TypeError
        items: list[dict[str, Any]] = []
        for item in data:
            if not isinstance(item, dict):
                raise TypeError
            items.append(item)
        return items
    except (ValueError, TypeError, KeyError):
        logger.warning("archetype and modifier registry returned a malformed body")
        raise _unavailable("malformed response") from None


def _build_archetype(item: dict[str, Any]) -> ArchetypeView:
    code = item.get("code")
    status = item.get("status")
    modifiers = item.get("applicableModifiers")
    milestone = item.get("ponrMilestone")
    if not isinstance(code, str) or not code:
        raise ValueError
    if not isinstance(status, str) or status not in ("active", "retired"):
        raise ValueError
    if not isinstance(modifiers, list) or not modifiers:
        raise ValueError
    modifier_codes: list[str] = []
    for modifier in modifiers:
        if not isinstance(modifier, str) or not modifier:
            raise ValueError
        modifier_codes.append(modifier)
    if not isinstance(milestone, str) or not milestone:
        raise ValueError
    return ArchetypeView(
        code=code,
        status=status,
        applicable_modifiers=tuple(modifier_codes),
        ponr_milestone=milestone,
    )


def _build_modifier(item: dict[str, Any]) -> ModifierView:
    code = item.get("code")
    status = item.get("status")
    value_type = item.get("valueType")
    if not isinstance(code, str) or not code:
        raise ValueError
    if not isinstance(status, str) or status not in ("active", "retired"):
        raise ValueError
    if value_type == "enumerated":
        allowed = item.get("allowedValues")
        if not isinstance(allowed, list) or not allowed:
            raise ValueError
        values: list[str] = []
        for value in allowed:
            if not isinstance(value, str) or not value:
                raise ValueError
            values.append(value)
        return ModifierView(
            code=code,
            status=status,
            value_type="enumerated",
            allowed_values=tuple(values),
        )
    if value_type == "integer":
        minimum = item.get("minimum")
        maximum = item.get("maximum")
        if (
            not isinstance(minimum, int)
            or isinstance(minimum, bool)
            or not isinstance(maximum, int)
            or isinstance(maximum, bool)
            or minimum > maximum
        ):
            raise ValueError
        return ModifierView(
            code=code,
            status=status,
            value_type="integer",
            minimum=minimum,
            maximum=maximum,
        )
    raise ValueError

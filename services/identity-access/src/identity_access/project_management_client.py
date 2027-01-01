"""The group-deletion guard's project-management client (design › D9).

``DELETE /userGroup/{id}`` must refuse (409 ``GroupOwnsProjects``) a group that
still owns a project, so the guard reads the project-management collection with
the **caller's own forwarded bearer token** (ADR-0035) before deleting:

    GET {base}/tmf-api/projectManagement/v5/customerProject
        ?ownerGroupId=<uuid>&fields=id,name&limit=10

with ``Authorization``, ``X-Correlation-Id`` and ``traceparent``.

**Base URL (SSM config seam, ADV-3).** The base URL is resolved at invocation
from the SSM parameter named by ``GALAXY_PM_API_ENDPOINT_PARAMETER`` (read via
``identity_access.config.pm_api_endpoint_parameter``; a ``GetParameter`` read
with ``WithDecryption=False``). A missing env var, an SSM error, an empty value
or a value outside the pinned API Gateway allowlist
``^https://[0-9a-z]{10}\\.execute-api\\.us-east-2\\.amazonaws\\.com/?$`` raises
503 ``ServiceUnavailable`` ``The policy configuration is unavailable`` with
**no request made and no token sent**. A rejected value is never cached and
never logged (one error log carries the parameter name and the correlation id
only); only a validated value is cached per execution environment (module-level
cache, first call per cold start).

**Bounded read.** Constants: connect timeout 1 s, total timeout 10 s, response
body cap 256 KiB, 10 listed projects, 120-character names, no retries,
``allow_redirects=False``. The default transport uses stdlib
``urllib.request`` (no new dependency); tests inject a transport double.

**Closed parsing and mapping.**

- 200 with ``X-Total-Count`` 0 and an empty list → an empty
  :class:`GroupOwnedProjects`;
- 200 non-empty → at most 10 listed projects, names truncated to 120
  characters, ``total`` from ``X-Total-Count`` (``N = total − listed`` in
  :meth:`GroupOwnedProjects.blocked_message`);
- only ``id``, ``name`` and ``X-Total-Count`` are read; extra body fields and
  headers are ignored;
- every other status (401/403/404/5xx/3xx), timeout, connection error, oversize
  body, missing or malformed header/body → 503 ``ServiceUnavailable`` ``The
  project-management service is unreachable; the user group was not deleted``,
  with no retry and no redirect followed. The forwarded token is never logged
  and never placed in an error message; transport errors are raised ``from
  None`` so no exception context can carry request headers.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import logging
import re
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from galaxy_common.tmf import TmfApiError, TmfErrorKind

from identity_access import config

__all__ = [
    "CONNECT_TIMEOUT_S",
    "CUSTOMER_PROJECT_PATH",
    "MAX_LISTED_PROJECTS",
    "MAX_PROJECT_NAME_CHARS",
    "MAX_RESPONSE_BYTES",
    "PROJECT_MANAGEMENT_BASE_PATH",
    "TOTAL_TIMEOUT_S",
    "GroupOwnedProjects",
    "HttpResponse",
    "HttpTransport",
    "OwnedProjectRef",
    "ProjectManagementClient",
    "UrllibTransport",
    "get_client",
    "list_group_owned_projects",
    "reset_endpoint_cache",
    "set_client",
]

logger = logging.getLogger(__name__)

#: The project-management API base path (contract › servers).
PROJECT_MANAGEMENT_BASE_PATH = "/tmf-api/projectManagement/v5"
#: The customerProject collection route the guard reads.
CUSTOMER_PROJECT_PATH = f"{PROJECT_MANAGEMENT_BASE_PATH}/customerProject"

#: The client budget (design › Deletion-guard flow, step 5).
CONNECT_TIMEOUT_S = 1.0
TOTAL_TIMEOUT_S = 10.0
MAX_RESPONSE_BYTES = 256 * 1024

#: Bounds for the 409 ``GroupOwnsProjects`` message (design › Error model).
MAX_LISTED_PROJECTS = 10
MAX_PROJECT_NAME_CHARS = 120

#: ADV-3: the only accepted SSM base-URL shape — an API Gateway host for the
#: region every Galaxy resource lives in, no userinfo/port/path/query/fragment.
_BASE_URL_PATTERN = re.compile(
    r"^https://[0-9a-z]{10}\.execute-api\.us-east-2\.amazonaws\.com/?$"
)

_POLICY_CONFIGURATION_MESSAGE = "The policy configuration is unavailable"
_UNREACHABLE_MESSAGE = (
    "The project-management service is unreachable; the user group was not deleted"
)

#: The validated base URL for this execution environment (set only after the
#: allowlist check passes; a rejected value is never cached).
_VALIDATED_BASE_URL: str | None = None


@dataclass(frozen=True)
class HttpResponse:
    """The transport's response: status, headers and raw body bytes."""

    status: int
    headers: dict[str, str]
    body: bytes


@runtime_checkable
class HttpTransport(Protocol):
    """The HTTP surface the guard client uses (injectable for tests)."""

    def get(self, *, url: str, headers: dict[str, str]) -> HttpResponse: ...


@dataclass(frozen=True)
class OwnedProjectRef:
    """One project owned by the group: its id and its bounded display name."""

    id: str
    name: str


@dataclass(frozen=True)
class GroupOwnedProjects:
    """The guard read's bounded result: the listed refs and the reported total."""

    projects: tuple[OwnedProjectRef, ...]
    total: int

    @property
    def is_empty(self) -> bool:
        """True when the group owns no project (the delete may proceed)."""
        return self.total == 0 and not self.projects

    def blocked_message(self, group_name: str) -> str:
        """The bounded ``GroupOwnsProjects`` message (design › Error model).

        ``User group '<name>' owns projects: <id1> (<name1>)[, ...][, and N
        more]`` — at most 10 listed, names already truncated to 120 characters,
        ``N = total − listed`` from ``X-Total-Count``.
        """
        listed = ", ".join(
            f"{project.id} ({project.name})" for project in self.projects
        )
        message = f"User group '{group_name}' owns projects: {listed}"
        remaining = self.total - len(self.projects)
        if remaining > 0:
            message = f"{message}, and {remaining} more"
        return message


# --------------------------------------------------------------------------
# The TMF error constructors (fixed messages, never the token or a value)
# --------------------------------------------------------------------------


def _configuration_unavailable() -> TmfApiError:
    """503 for an unreadable, missing or out-of-allowlist base URL (ADV-3)."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="ServiceUnavailable",
        message=_POLICY_CONFIGURATION_MESSAGE,
    )


def _unreachable() -> TmfApiError:
    """503 for every project-management read failure (nothing is deleted)."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="ServiceUnavailable",
        message=_UNREACHABLE_MESSAGE,
    )


def _log_extra(correlation_id: str | None, **fields: Any) -> dict[str, Any]:
    """Log extras: the correlation id when given, else the logging filter's."""
    if correlation_id is not None:
        fields["correlation_id"] = correlation_id
    return fields


# --------------------------------------------------------------------------
# SSM base-URL resolution and validation (ADV-3)
# --------------------------------------------------------------------------


def reset_endpoint_cache() -> None:
    """Clear the per-execution-environment base-URL cache (tests)."""
    global _VALIDATED_BASE_URL
    _VALIDATED_BASE_URL = None


def _validated_base_url(value: str) -> str | None:
    """Return the normalised base URL, or None when outside the allowlist."""
    if not isinstance(value, str):
        return None
    if _BASE_URL_PATTERN.fullmatch(value) is None:
        return None
    return value.rstrip("/")


def _default_parameter_resolver(parameter_name: str) -> str:
    """The default SSM ``GetParameter`` read (no decryption needed)."""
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


def _resolve_base_url(
    parameter_resolver: Callable[[str], str] | None,
    correlation_id: str | None,
) -> str:
    """Resolve, validate and cache the project-management API base URL.

    A rejected or unreadable value raises 503 ``The policy configuration is
    unavailable`` and is not cached. The error log carries the parameter name
    and the correlation id — never the malformed value or the forwarded token.
    """
    global _VALIDATED_BASE_URL
    if _VALIDATED_BASE_URL is not None:
        return _VALIDATED_BASE_URL
    parameter_name = config.pm_api_endpoint_parameter()
    if not parameter_name:
        logger.error(
            "project-management endpoint parameter is not configured",
            extra=_log_extra(correlation_id, parameter=parameter_name),
        )
        raise _configuration_unavailable()
    resolver = (
        parameter_resolver
        if parameter_resolver is not None
        else _default_parameter_resolver
    )
    try:
        value = resolver(parameter_name)
    except TimeoutError:
        logger.error(
            "project-management endpoint parameter %s lookup timed out",
            parameter_name,
            extra=_log_extra(correlation_id, parameter=parameter_name),
        )
        raise _configuration_unavailable() from None
    except Exception as exc:  # noqa: BLE001 - any SSM failure fails closed
        logger.error(
            "project-management endpoint parameter %s lookup failed",
            parameter_name,
            extra=_log_extra(
                correlation_id,
                parameter=parameter_name,
                failure=type(exc).__name__,
            ),
        )
        raise _configuration_unavailable() from None
    if not isinstance(value, str) or not value:
        logger.error(
            "project-management endpoint parameter %s is empty",
            parameter_name,
            extra=_log_extra(correlation_id, parameter=parameter_name),
        )
        raise _configuration_unavailable()
    base_url = _validated_base_url(value)
    if base_url is None:
        logger.error(
            "project-management endpoint parameter %s holds a value outside "
            "the allowlist",
            parameter_name,
            extra=_log_extra(correlation_id, parameter=parameter_name),
        )
        raise _configuration_unavailable()
    _VALIDATED_BASE_URL = base_url
    return base_url


# --------------------------------------------------------------------------
# Request construction and closed response parsing
# --------------------------------------------------------------------------


def _canonical_uuid(value: str | uuid.UUID) -> str | None:
    """Return the canonical lowercase UUID string, or None when not a UUID."""
    if isinstance(value, uuid.UUID):
        return str(value)
    if not isinstance(value, str):
        return None
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _bad_header(value: str) -> bool:
    """True when a value carries a control character (header injection)."""
    return any(ord(char) < 0x20 or char == "\x7f" for char in value)


def _build_headers(
    authorization: str,
    correlation_id: str | None,
    traceparent: str | None,
) -> dict[str, str]:
    """The outbound headers: forwarded bearer token, tracing only."""
    if not isinstance(authorization, str) or not authorization.strip():
        logger.warning("project-management guard read has no forwarded token")
        raise _unreachable()
    headers = {"Authorization": authorization, "Accept": "application/json"}
    if correlation_id:
        headers["X-Correlation-Id"] = correlation_id
    if traceparent:
        headers["traceparent"] = traceparent
    if any(_bad_header(value) for value in headers.values()):
        logger.warning("project-management guard read has an invalid request header")
        raise _unreachable()
    return headers


def _header_value(headers: Mapping[str, str], name: str) -> str | None:
    """Case-insensitive single header lookup."""
    lowered = name.lower()
    for key, value in headers.items():
        if str(key).lower() == lowered:
            return str(value)
    return None


def _malformed(correlation_id: str | None) -> TmfApiError:
    """Log one warning and return the 503 for a malformed response."""
    logger.warning(
        "project-management guard read returned a malformed body",
        extra=_log_extra(correlation_id),
    )
    return _unreachable()


def _parse_owned_projects(
    body: bytes,
    headers: Mapping[str, str],
    correlation_id: str | None,
) -> GroupOwnedProjects:
    """Closed parsing of ``id``, ``name`` and ``X-Total-Count`` only."""
    raw_total = _header_value(headers, "X-Total-Count")
    if raw_total is None:
        raise _malformed(correlation_id)
    total_text = raw_total.strip()
    if not total_text.isascii() or not total_text.isdigit():
        raise _malformed(correlation_id)
    total = int(total_text)
    try:
        data: Any = json.loads(body)
    except ValueError:
        raise _malformed(correlation_id) from None
    if not isinstance(data, list):
        raise _malformed(correlation_id)
    parsed: list[OwnedProjectRef] = []
    for item in data:
        if not isinstance(item, dict):
            raise _malformed(correlation_id)
        project_id = item.get("id")
        name = item.get("name")
        if not isinstance(project_id, str) or not project_id:
            raise _malformed(correlation_id)
        if not isinstance(name, str):
            raise _malformed(correlation_id)
        parsed.append(
            OwnedProjectRef(id=project_id, name=name[:MAX_PROJECT_NAME_CHARS])
        )
    if total == 0 and parsed:
        raise _malformed(correlation_id)
    if total > 0 and not parsed:
        raise _malformed(correlation_id)
    if len(parsed) > total:
        raise _malformed(correlation_id)
    listed = tuple(parsed[:MAX_LISTED_PROJECTS])
    return GroupOwnedProjects(projects=listed, total=total)


# --------------------------------------------------------------------------
# The default transport: stdlib urllib.request (no redirects, bounded)
# --------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: a 3xx surfaces as its status to the client."""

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


class _BoundedHTTPSConnection(http.client.HTTPSConnection):
    """Connect within 1 s, then keep the whole exchange within 10 s."""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> None:
        # urllib passes timeout=req.timeout; pin the connect budget to the
        # client constant and switch to the total budget after connect.
        super().__init__(host, port=port, timeout=CONNECT_TIMEOUT_S, **kwargs)
        self._deadline: float | None = None

    def connect(self) -> None:
        super().connect()
        self._deadline = time.monotonic() + TOTAL_TIMEOUT_S
        if self.sock is not None:
            self.sock.settimeout(TOTAL_TIMEOUT_S)

    def _apply_deadline(self) -> None:
        if self._deadline is None:
            return
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("project-management read exceeded the total timeout")
        if self.sock is not None:
            self.sock.settimeout(remaining)

    def request(
        self,
        method: str,
        url: str,
        body: Any = None,
        headers: Any = None,
        *,
        encode_chunked: bool = False,
    ) -> None:
        self._apply_deadline()
        super().request(
            method,
            url,
            body=body,
            headers=headers,
            encode_chunked=encode_chunked,
        )

    def getresponse(self) -> http.client.HTTPResponse:
        self._apply_deadline()
        return super().getresponse()


class _BoundedHTTPSHandler(urllib.request.HTTPSHandler):
    """The opener's HTTPS handler using the bounded connection class."""

    def https_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(_BoundedHTTPSConnection, req)


class UrllibTransport:
    """The default transport: stdlib ``urllib.request``, no new dependency.

    Redirects are never followed, the connect wait is pinned to 1 s and the
    exchange to 10 s, and the body read stops one byte past the 256 KiB cap so
    an oversize response is reflected without buffering it all.
    """

    def get(self, *, url: str, headers: dict[str, str]) -> HttpResponse:
        request = urllib.request.Request(url, headers=headers, method="GET")
        opener = urllib.request.build_opener(_NoRedirect(), _BoundedHTTPSHandler())
        try:
            with opener.open(request, timeout=TOTAL_TIMEOUT_S) as response:
                status = int(response.status)
                response_headers = {
                    str(key).lower(): str(value)
                    for key, value in response.headers.items()
                }
                if status != 200:
                    return HttpResponse(
                        status=status, headers=response_headers, body=b""
                    )
                body = self._read_bounded(response)
                return HttpResponse(status=status, headers=response_headers, body=body)
        except urllib.error.HTTPError as exc:
            error_headers: dict[str, str] = {}
            raw_headers: Any = getattr(exc, "headers", None)
            if raw_headers is not None:
                error_headers = {
                    str(key).lower(): str(value) for key, value in raw_headers.items()
                }
            status_code = int(exc.code) if exc.code is not None else 500
            with contextlib.suppress(Exception):
                exc.close()
            return HttpResponse(status=status_code, headers=error_headers, body=b"")

    def _read_bounded(self, response: Any) -> bytes:
        chunks: list[bytes] = []
        size = 0
        while True:
            allowed = MAX_RESPONSE_BYTES - size + 1
            chunk = response.read(min(65536, allowed))
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_RESPONSE_BYTES:
                raise ValueError("project-management response exceeded the size cap")
            chunks.append(chunk)
        return b"".join(chunks)


# --------------------------------------------------------------------------
# The client
# --------------------------------------------------------------------------


class ProjectManagementClient:
    """The deletion guard's bounded read of the project-management collection."""

    def __init__(
        self,
        *,
        parameter_resolver: Callable[[str], str] | None = None,
        transport: HttpTransport | None = None,
    ) -> None:
        self._parameter_resolver = parameter_resolver
        self._transport: HttpTransport = (
            transport if transport is not None else UrllibTransport()
        )

    def list_group_owned_projects(
        self,
        group_id: str | uuid.UUID,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> GroupOwnedProjects:
        """Read the projects owned by ``group_id`` with the forwarded token.

        ``authorization`` is the full inbound ``Authorization`` header value
        (``Bearer <token>``) — the caller's own token is forwarded unchanged.

        Returns an empty result when the group owns no project; raises
        :class:`~galaxy_common.tmf.TmfApiError` 400 ``InvalidInput`` for a
        non-UUID group id, 503 ``The policy configuration is unavailable`` for
        an unavailable/invalid SSM base URL, and 503 ``The project-management
        service is unreachable; the user group was not deleted`` for any read
        failure (status, timeout, connection error, oversize or malformed
        response).
        """
        canonical = _canonical_uuid(group_id)
        if canonical is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="groupId must be a UUID",
            )
        base_url = _resolve_base_url(self._parameter_resolver, correlation_id)
        headers = _build_headers(authorization, correlation_id, traceparent)
        url = (
            f"{base_url}{CUSTOMER_PROJECT_PATH}"
            f"?ownerGroupId={canonical}&fields=id,name&limit={MAX_LISTED_PROJECTS}"
        )
        try:
            response = self._transport.get(url=url, headers=headers)
        except TmfApiError:
            raise
        except TimeoutError:
            logger.warning(
                "project-management guard read timed out",
                extra=_log_extra(correlation_id),
            )
            raise _unreachable() from None
        except Exception as exc:  # noqa: BLE001 - any transport failure -> 503
            logger.warning(
                "project-management guard read failed",
                extra=_log_extra(correlation_id, failure=type(exc).__name__),
            )
            raise _unreachable() from None
        if response.status != 200:
            logger.warning(
                "project-management guard read returned an unexpected status",
                extra=_log_extra(
                    correlation_id, upstream_status=(response.status // 100) * 100
                ),
            )
            raise _unreachable()
        if len(response.body) > MAX_RESPONSE_BYTES:
            logger.warning(
                "project-management guard read returned an oversized body",
                extra=_log_extra(correlation_id),
            )
            raise _unreachable()
        return _parse_owned_projects(response.body, response.headers, correlation_id)


# --------------------------------------------------------------------------
# The module-level seam for the handler (task 3.4)
# --------------------------------------------------------------------------

_default_client: ProjectManagementClient | None = None


def set_client(client: ProjectManagementClient | None) -> None:
    """Replace the default guard client (tests; ``None`` restores production)."""
    global _default_client
    _default_client = client


def get_client() -> ProjectManagementClient:
    """The default guard client, created lazily per execution environment."""
    global _default_client
    if _default_client is None:
        _default_client = ProjectManagementClient()
    return _default_client


def list_group_owned_projects(
    group_id: str | uuid.UUID,
    *,
    authorization: str,
    correlation_id: str | None = None,
    traceparent: str | None = None,
) -> GroupOwnedProjects:
    """Read the projects owned by a group via the default guard client."""
    return get_client().list_group_owned_projects(
        group_id,
        authorization=authorization,
        correlation_id=correlation_id,
        traceparent=traceparent,
    )

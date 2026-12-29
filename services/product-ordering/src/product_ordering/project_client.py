"""The project-management release-view read client (task 3.2; design ›
Integration; design › Configuration — SSM config seam; ADR-0045 revision;
threat-model S2/D1/I2).

Two bounded reads share the transport, base path and M2M token (design ›
Integration):

- ``GET {endpoint}/tmf-api/projectManagement/v5/customerProject/{id}/releaseView``
  — the child-order intake read, keyed by the referenced project id (a 404 is
  the permanent ``400 InvalidReference``);
- ``GET {endpoint}/tmf-api/projectManagement/v5/order/{orderId}/releaseView``
  — the umbrella-revision intake read, keyed by the supplemented umbrella
  order id (the authoritative order-feed link; an order-scoped 404 is the
  retryable ``503 ProjectManagementUnavailable``).

with the component's **own** M2M client-credentials token (the delivered
``product_ordering.m2m`` provider — the same secret is reused, no new secret).

**Base URL (SSM config seam, board m-4084).** The base URL is resolved **at
invocation** from the SSM parameter named by the static env var
``PROJECT_MANAGEMENT_BASE_URL_PARAM``
(``/galaxy/<env>/project-management/api-endpoint`` — resolved through
``config.project_management_base_url_param``) via the platform's Parameters
mechanism (a cached boto3 ``GetParameter`` read). The project-management stack
is the sole writer of the parameter, from its own endpoint output; it is
**never** request- or event-derived and the referenced project's ``href`` is
never fetched (no SSRF surface). The project id is canonicalised and
percent-encoded so a crafted value can never alter the route.

- **Bounded cache / fresh-read semantics (ADR-0045):** the **base URL is
  cached per execution environment** (this client instance; a successful
  parameter read is kept for its lifetime — negative results are never cached,
  so an idempotent retry re-reads); the **release-view response is never
  cached** — site release state is read fresh on every intake.
- **One bounded call per intake:** the project's identity, customer (the
  PM-scoping key), state and every site's release state/change path come back
  in a single GET.
- **Timeouts and retries:** connect 2 s / read 10 s; **no retries in the request
  path** (retry ownership is layered, AGENTS.md §2.4 — the sender retries with
  the same idempotency key on the sync entry, SQS redelivery covers the async
  entry).
- **Error mapping:** a missing, unreadable or invalid SSM parameter, a
  connection error, timeout, 5xx, 3xx, 401/403 (own-token misconfiguration),
  any other unexpected status, a malformed body or a token-provider failure ⇒
  ``503 ProjectManagementUnavailable`` (fail closed, nothing stored). A
  project-management **404** for the named project is a **permanent**
  validation failure ⇒ ``400 InvalidReference`` (never a retry, never a 503). A
  malformed / non-UUID project id is refused at the boundary with ``400
  InvalidReference`` before any request is made.
"""

from __future__ import annotations

import http.client
import json
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import quote, urlsplit

from galaxy_common.tmf import TmfApiError, TmfErrorKind
from pydantic import BaseModel, Field, ValidationError

from product_ordering import config

__all__ = [
    "CONNECT_TIMEOUT_S",
    "READ_TIMEOUT_S",
    "ChangePath",
    "ProjectClient",
    "ProjectReleaseView",
    "ProjectReleaseViewSite",
    "ProjectState",
    "ProjectTransport",
    "ReleaseState",
]

logger = logging.getLogger(__name__)

#: Connect / read timeouts — the design › Integration budget (one round trip).
CONNECT_TIMEOUT_S = 2.0
READ_TIMEOUT_S = 10.0
_MAX_RESPONSE_BYTES = 1024 * 1024

#: The project-management contract base path (the ``releaseView`` route).
_API_BASE_PATH = "/tmf-api/projectManagement/v5"

#: The contract's site release lifecycle states (``SiteReleaseState``).
ReleaseState = Literal["unreleased", "released"]
#: The contract's derived site change paths (``SiteChangePath``).
ChangePath = Literal["inPlace", "inFlightChange", "changeOrder"]
#: The contract's customer-project states.
ProjectState = Literal["active", "closed"]


# --------------------------------------------------------------------------
# The boundary models (Pydantic v2; contract › ProjectReleaseView)
# --------------------------------------------------------------------------


class ProjectReleaseViewSite(BaseModel):
    """A site entry of the project release view (contract ›
    ``ProjectReleaseViewSite``). ``siteCode`` is the order's ``place[].code``
    — the intake gate's join key — and ``releaseState``/``changePath`` are
    required; the rest is optional."""

    siteId: str | None = None
    siteCode: str = Field(min_length=1)
    siteName: str | None = None
    releaseState: ReleaseState
    changePath: ChangePath
    rolloutGroupId: str | None = None
    releaseId: str | None = None


class ProjectReleaseView(BaseModel):
    """The bounded read model product-ordering consumes in one round trip
    (contract › ``ProjectReleaseView``): the project's identity, customer and
    state plus every site's release state and derived change path."""

    customerProjectId: str = Field(min_length=1)
    customerExternalId: str = Field(min_length=1)
    state: ProjectState
    sites: list[ProjectReleaseViewSite]


# --------------------------------------------------------------------------
# The transport seam (injectable for tests — the OrderTransport pattern)
# --------------------------------------------------------------------------


@runtime_checkable
class ProjectTransport(Protocol):
    """The HTTP surface :class:`ProjectClient` uses (injectable for tests)."""

    def get(self, *, url: str, headers: dict[str, str]) -> tuple[int, bytes]: ...


class _BoundedTransport:
    """The default ``http.client`` transport: connect 2 s / read 10 s, bounded
    response, **no redirects followed**, no retries (the base URL is
    infrastructure-written configuration — one bounded GET per call)."""

    def __init__(
        self,
        *,
        connect_timeout_s: float,
        read_timeout_s: float,
        max_bytes: int,
    ) -> None:
        self._connect = connect_timeout_s
        self._read = read_timeout_s
        self._max = max_bytes

    def get(self, *, url: str, headers: dict[str, str]) -> tuple[int, bytes]:
        parts = urlsplit(url)
        secure = parts.scheme == "https"
        cls = http.client.HTTPSConnection if secure else http.client.HTTPConnection
        host = parts.hostname or ""
        port = parts.port or (443 if secure else 80)
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        conn = cls(host, port, timeout=self._connect)
        try:
            conn.request("GET", path, headers=headers)
            if conn.sock is not None:
                # A service that has been idle needs seconds before the first byte,
                # so the header wait has the read budget, not the connect timeout.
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


# --------------------------------------------------------------------------
# The TMF error constructors (error hygiene — no upstream detail, no secrets)
# --------------------------------------------------------------------------


def _unavailable() -> TmfApiError:
    """The 503 for every outage shape (fail closed, nothing stored)."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="ProjectManagementUnavailable",
        message=(
            "Project-management is unavailable; hierarchy references could not "
            "be validated, order not accepted, retry with the same idempotency "
            "key"
        ),
    )


def _project_not_found(project_id: str) -> TmfApiError:
    """The 400 for a project-management 404 — a **permanent** validation
    failure (the named project does not exist), never a retry."""
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidReference",
        message=f"project reference '{project_id}' does not exist",
    )


# --------------------------------------------------------------------------
# The SSM base-URL parameter validation
# --------------------------------------------------------------------------


def _endpoint_from_parameter(value: Any) -> str | None:
    """Validate the SSM base-URL parameter value and return the API endpoint
    (``scheme://host[:port]``), or None when the value is unusable.

    The project-management stack writes its own ``ApiEndpoint`` output — the
    bare HTTP API endpoint (``https://<api>.execute-api.<region>.amazonaws.com``
    — the ``api-endpoint`` parameter). A value that already carries the
    contract base path (``/tmf-api/projectManagement/v5``, with or without a
    trailing slash) is accepted and normalised to the endpoint as well.
    Anything else — not an absolute http(s) URL, credentials, a query/fragment,
    a foreign path — is invalid: the caller fails closed with a 503.
    """
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or any(char.isspace() for char in raw):
        return None
    parts = urlsplit(raw)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.query or parts.fragment:
        return None
    try:
        _ = parts.port
    except ValueError:
        return None
    path = parts.path.rstrip("/")
    if path not in ("", _API_BASE_PATH):
        return None
    return f"{parts.scheme}://{parts.netloc}"


# --------------------------------------------------------------------------
# The client
# --------------------------------------------------------------------------


class ProjectClient:
    """The bounded project-management release-view read client.

    The base URL is resolved at invocation from the SSM parameter named by
    ``PROJECT_MANAGEMENT_BASE_URL_PARAM`` (cached per execution environment —
    this instance); the release-view response is never cached.
    """

    def __init__(
        self,
        *,
        parameter_name: str | None = None,
        token_provider: Callable[[], str] | None = None,
        transport: ProjectTransport | None = None,
        ssm_client: Any | None = None,
    ) -> None:
        self._parameter_name = parameter_name
        self._token_provider = token_provider
        self._transport: ProjectTransport = (
            transport
            if transport is not None
            else _BoundedTransport(
                connect_timeout_s=CONNECT_TIMEOUT_S,
                read_timeout_s=READ_TIMEOUT_S,
                max_bytes=_MAX_RESPONSE_BYTES,
            )
        )
        self._ssm_client = ssm_client
        # The base URL cache (per execution environment); the response is
        # never cached.
        self._endpoint: str | None = None

    def get_release_view(
        self, project_id: str, *, correlation_id: str = ""
    ) -> ProjectReleaseView:
        """The customer project's release view (child-order intake), or raise.

        - a malformed / non-UUID project id → ``400 InvalidReference`` (no
          parameter read and no request is made — path tricks are excluded at
          the boundary);
        - a missing, unreadable or invalid SSM base-URL parameter → ``503
          ProjectManagementUnavailable`` (fail closed; the failure is not
          cached, so an idempotent retry re-reads);
        - a project-management **404** (the named project does not exist) →
          ``400 InvalidReference`` (a permanent validation failure, never a
          retry);
        - connection error, timeout, 5xx, 3xx, 401/403 or any other unexpected
          status, a malformed body or a token-provider failure → ``503
          ProjectManagementUnavailable`` (fail closed, nothing stored);
        - a 200 with a malformed payload or a different project id → ``503
          ProjectManagementUnavailable`` (unusable data fails closed).
        """
        canonical = _canonical_uuid(project_id)
        if canonical is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidReference",
                message=(
                    f"project reference '{project_id}' is not a valid customer "
                    "project id"
                ),
            )
        return self._read_release_view(
            path=f"/customerProject/{quote(canonical, safe='')}/releaseView",
            expected_project_id=canonical,
            not_found=_project_not_found(project_id),
            correlation_id=correlation_id,
        )

    def get_release_view_for_order(
        self, order_id: str, *, correlation_id: str = ""
    ) -> ProjectReleaseView:
        """The release view of the project linked to a product order
        (umbrella-revision intake; F-01/F-02, ADR-0045), or raise.

        Calls ``GET …/order/{orderId}/releaseView``: project-management resolves
        the linked project authoritatively from the order-feed link, so the
        caller cannot select another project. An **order-scoped 404** means the
        order is not yet linked to a project (an order-feed projection lag) and
        maps — like every other outage shape — to the retryable ``503
        ProjectManagementUnavailable`` (never the project-scoped permanent
        ``400``). A malformed order id fails closed the same way without a
        request; an otherwise malformed/unusable payload is ``503``.
        """
        canonical = _canonical_uuid(order_id)
        if canonical is None:
            raise _unavailable()
        return self._read_release_view(
            path=f"/order/{quote(canonical, safe='')}/releaseView",
            expected_project_id=None,
            not_found=_unavailable(),
            correlation_id=correlation_id,
        )

    def _read_release_view(
        self,
        *,
        path: str,
        expected_project_id: str | None,
        not_found: TmfApiError,
        correlation_id: str,
    ) -> ProjectReleaseView:
        endpoint = self._resolve_endpoint()

        try:
            token = (
                self._token_provider()
                if self._token_provider is not None
                else _default_token_provider()()
            )
        except Exception as exc:  # noqa: BLE001 — any token failure is an
            # outage: the error names only the exception type.
            logger.warning(
                "project-management lookup failed",
                extra={"failure": type(exc).__name__},
            )
            raise _unavailable() from None

        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if correlation_id:
            headers["X-Correlation-Id"] = correlation_id
        url = f"{endpoint}{_API_BASE_PATH}{path}"
        try:
            status, body = self._transport.get(url=url, headers=headers)
        except Exception as exc:  # noqa: BLE001 — any transport error is an
            # outage: the error names only the exception type.
            logger.warning(
                "project-management lookup failed",
                extra={"failure": type(exc).__name__},
            )
            raise _unavailable() from None
        if status == 404:
            raise not_found
        if status != 200:
            # 5xx, 3xx, 401/403 (own-token misconfiguration) and every other
            # unexpected status are treated as unavailable; the response
            # carries no upstream detail.
            logger.warning(
                "project-management lookup failed",
                extra={"upstream_status": status // 100},
            )
            raise _unavailable()
        return self._parse(body, expected_project_id=expected_project_id)

    def _resolve_endpoint(self) -> str:
        """The API endpoint from the SSM parameter (cached per instance).

        A successful read is cached; a missing parameter name, an SSM read
        failure, a malformed response or an invalid value raises ``503
        ProjectManagementUnavailable`` and is **not** cached (an idempotent
        retry re-reads).
        """
        if self._endpoint is not None:
            return self._endpoint
        name = self._parameter_name
        if not name:
            name = config.project_management_base_url_param()
        if not name:
            logger.warning("project-management base URL parameter is not configured")
            raise _unavailable()
        try:
            response = self._ssm().get_parameter(Name=name)
            value = response["Parameter"]["Value"]
        except Exception as exc:  # noqa: BLE001 — any SSM failure is an outage:
            # the error names only the exception type.
            logger.warning(
                "project-management base URL parameter read failed",
                extra={"failure": type(exc).__name__},
            )
            raise _unavailable() from None
        endpoint = _endpoint_from_parameter(value)
        if endpoint is None:
            logger.warning("project-management base URL parameter is invalid")
            raise _unavailable()
        self._endpoint = endpoint
        return endpoint

    def _ssm(self) -> Any:
        """The SSM client (lazy boto3 read — cached per execution environment)."""
        if self._ssm_client is None:
            import boto3

            self._ssm_client = boto3.client("ssm", region_name="us-east-2")
        return self._ssm_client

    @staticmethod
    def _parse(body: bytes, *, expected_project_id: str | None) -> ProjectReleaseView:
        try:
            data: Any = json.loads(body)
            if not isinstance(data, dict):
                raise TypeError("body is not a JSON object")
            view = ProjectReleaseView.model_validate(data)
        except (ValueError, TypeError, ValidationError) as exc:
            logger.warning("project-management returned a malformed release view")
            raise _unavailable() from exc
        view_project_id = _canonical_uuid(view.customerProjectId)
        if view_project_id is None:
            logger.warning("project-management returned an invalid project id")
            raise _unavailable()
        if expected_project_id is not None and view_project_id != expected_project_id:
            # The read was by project id; a different project is unusable data.
            logger.warning("project-management returned a different project")
            raise _unavailable()
        return view


def _canonical_uuid(value: str) -> str | None:
    """The canonical UUID form, or None when the id is not a UUID (excludes
    path tricks without an upstream call — the OrderClient pattern)."""
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _default_token_provider() -> Callable[[], str]:
    """The component's own M2M token provider (reused — no new secret)."""
    from product_ordering import m2m

    return m2m.m2m_token_provider()

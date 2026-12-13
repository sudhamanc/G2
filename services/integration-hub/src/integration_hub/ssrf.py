"""The SSRF resolve-validate-pin transport (design §5, D8; F-03).

https only, userinfo and non-443 ports rejected, IDNA-normalized host,
registered-host pinning in both modes, ``getaddrinfo`` with **all**
resolved IPs validated (private/loopback/link-local incl.
169.254.169.254/reserved/multicast/unspecified plus the explicit deny
prefix ``2002::/16``), socket connect to the validated IP with
``server_hostname`` (SNI + Host preserved), no connection reuse across
validations, redirects never followed. Save-time validation runs steps
1–4 without a request.

The transport is the **only** way the hub reaches a registered system
over REST: every call resolves and pins fresh (no DNS cache, no pooling,
no keep-alive — a socket can never outlive or bypass the validation
that produced it), and a 3xx response is returned to the classifier
(``target-redirect``, non-retryable) instead of being followed.
"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

__all__ = [
    "HttpResponse",
    "PinnedHttpClient",
    "SsrfBlockedError",
    "ValidatedTarget",
    "normalize_host",
    "parse_url",
    "resolve_and_validate",
    "validate_ip",
    "validate_url",
]

#: The only accepted port (F-03: no allow-listed exceptions in this change).
ALLOWED_PORT = 443

#: The explicit deny prefix — 6to4 (F-03): its embedded IPv4 can carry a
#: blocked address while passing every ``ipaddress`` property check.
DENY_6TO4 = ipaddress.ip_network("2002::/16")

#: The resolver seam (``socket.getaddrinfo`` shape) — injectable for tests.
Resolver = Callable[[str, int], list[tuple[Any, ...]]]


class SsrfBlockedError(Exception):
    """The URL/IP was rejected by the guard — **before any network request**.

    The message names the rejected property, never the resolved address of
    a blocked target beyond what the registry itself already holds.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"ssrf-blocked: {reason}")


@dataclass(frozen=True)
class ParsedTarget:
    """The hardened URL parse (design §5 step 1)."""

    host: str  # normalized (lowercase, IDNA-encoded)
    port: int
    path: str  # path + query, "" → "/"


@dataclass(frozen=True)
class ValidatedTarget:
    """A URL that passed steps 1–4 (resolve + validate; no request made)."""

    target: ParsedTarget
    ips: tuple[str, ...]  # every validated resolved IP


@dataclass(frozen=True)
class HttpResponse:
    """The target's response (redirects are returned, never followed)."""

    status: int
    headers: dict[str, str]
    body: bytes


def normalize_host(host: str) -> str:
    """Lowercase and IDNA-encode the host to ASCII (design §5 step 1)."""
    try:
        return host.lower().encode("idna").decode("ascii")
    except (UnicodeError, ValueError) as exc:
        raise SsrfBlockedError("host is not IDNA-encodable") from exc


def parse_url(url: str) -> ParsedTarget:
    """Parse + scheme hardening (design §5 step 1).

    Rejects: non-https schemes (``http://`` → blocked), userinfo
    (``https://user:pass@host`` — a parsing-ambiguity and credential-leak
    vector) and any port other than 443. The host is normalized before
    comparison and resolution.
    """
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise SsrfBlockedError("url is not parseable") from exc
    if parts.scheme != "https":
        raise SsrfBlockedError("only https endpoints are allowed")
    if (
        parts.username is not None
        or parts.password is not None
        or "@" in (parts.netloc or "")
    ):
        raise SsrfBlockedError("userinfo in a URL is rejected")
    if not parts.hostname:
        raise SsrfBlockedError("url carries no host")
    # SR-01: ``urlsplit`` does not validate the port — ``parts.port`` raises a
    # raw ``ValueError`` for e.g. ``https://host:abc``. Contain it here so a
    # malformed port is a blocked URL (400 at the registry boundary), never a
    # contained 500.
    try:
        raw_port = parts.port
    except ValueError as exc:
        raise SsrfBlockedError("port is not a valid integer") from exc
    port = raw_port if raw_port is not None else ALLOWED_PORT
    if port != ALLOWED_PORT:
        raise SsrfBlockedError("only port 443 is allowed")
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    return ParsedTarget(host=normalize_host(parts.hostname), port=port, path=path)


def validate_ip(ip_str: str) -> None:
    """Validate one resolved IP (design §5 step 4).

    Rejects private/loopback/link-local (incl. the cloud-metadata address
    169.254.169.254)/reserved/multicast/unspecified **and the explicit deny
    prefix ``2002::/16``** (6to4). IPv4-mapped and NAT64 forms are caught by
    the ``ipaddress`` properties on the pinned Python 3.13 (re-verified:
    ``::ffff:169.254.169.254`` → ``is_private``, ``64:ff9b::`` →
    ``is_reserved``); the mapped form is additionally validated explicitly.
    """
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError as exc:
        raise SsrfBlockedError("resolved address is not an IP literal") from exc
    if ip.version == 6:
        if ip in DENY_6TO4:
            raise SsrfBlockedError("6to4 addresses (2002::/16) are denied")
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            validate_ip(str(mapped))
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        raise SsrfBlockedError("resolved address is in a blocked range")


def resolve_and_validate(
    hostname: str, *, resolver: Resolver | None = None
) -> tuple[str, ...]:
    """Resolve the hostname and validate **all** resolved IPs (steps 3–4).

    One bad IP rejects the whole call (no partial pinning). The resolver is
    injectable for tests; production uses :func:`socket.getaddrinfo`.
    """
    resolve: Resolver = resolver or socket.getaddrinfo
    try:
        infos = resolve(hostname, ALLOWED_PORT)
    except (socket.gaierror, OSError) as exc:
        raise SsrfBlockedError("hostname does not resolve") from exc
    ips: list[str] = []
    for info in infos:
        # getaddrinfo rows: (family, type, proto, canonname, sockaddr)
        sockaddr = info[4]
        ip_str = str(sockaddr[0])
        validate_ip(ip_str)
        ips.append(ip_str)
    if not ips:
        raise SsrfBlockedError("hostname resolves to no addresses")
    return tuple(ips)


def validate_url(
    url: str,
    *,
    registered_host: str | None = None,
    resolver: Resolver | None = None,
) -> ValidatedTarget:
    """Steps 1–4 — the save-time validation (no request is made).

    ``registered_host`` applies the registered-host pinning (step 2): the
    host must equal the entry's registered ``baseUrl`` host — applied in
    **both** modes (an unregistered host is rejected in any mode).
    """
    target = parse_url(url)
    if registered_host is not None:
        expected = normalize_host(registered_host)
        if target.host != expected:
            raise SsrfBlockedError("host is not the entry's registered host")
    ips = resolve_and_validate(target.host, resolver=resolver)
    return ValidatedTarget(target=target, ips=ips)


def _open_pinned_socket(
    target: ParsedTarget,
    ip: str,
    *,
    connect_timeout_s: float,
) -> ssl.SSLSocket:
    """Connect to the **validated IP** with SNI = the original hostname.

    Closing the DNS-rebinding TOCTOU: the OS cannot re-resolve between
    check and connect. A fresh socket per call — no pooling, no keep-alive.
    The address family comes from the validated IP itself (no second
    resolution — the IP validated in step 3–4 is the one connected to).
    """
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(connect_timeout_s)
    try:
        sock.connect((ip, target.port))
    except OSError:
        sock.close()
        raise
    context = ssl.create_default_context()
    try:
        return context.wrap_socket(sock, server_hostname=target.host)
    except OSError:
        sock.close()
        raise


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """An HTTPS connection over an already-pinned, validated socket."""

    def __init__(self, host: str, sock: ssl.SSLSocket, timeout: float) -> None:
        super().__init__(host, timeout=timeout)
        self._pinned_sock = sock

    def connect(self) -> None:
        self.sock = self._pinned_sock


class PinnedHttpClient:
    """The resolve-validate-pin HTTP client (design §5 steps 3–6).

    Every :meth:`request` resolves and validates fresh, connects to a
    validated IP with SNI/Host preserved, sends the request and returns the
    response **without following redirects** (a redirect to a new host would
    bypass the guard). Connect-phase failures get **at most one immediate
    retry** (a fresh resolve+pin); read timeouts are **not retried** — a
    read-phase :class:`TimeoutError` propagates to the caller (whose durable
    step owns all further retries), so the transport classifies it as
    ``target-timeout`` (AGENTS.md §2.4, test-1).
    """

    def __init__(self, *, resolver: Resolver | None = None) -> None:
        self._resolver = resolver

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        connect_timeout_s: float = 3.0,
        read_timeout_s: float = 15.0,
    ) -> HttpResponse:
        """One outbound call through the guard (raises :class:`SsrfBlockedError`)."""
        target = parse_url(url)
        # Registered-host pinning is the caller's job (it holds the entry);
        # the guard here is scheme/port/userinfo + resolve-validate-pin.
        ips = resolve_and_validate(target.host, resolver=self._resolver)
        last_error: BaseException | None = None
        for _attempt in range(2):  # at most one immediate connection retry
            sock: ssl.SSLSocket | None = None
            try:
                sock = _open_pinned_socket(
                    target,
                    ips[0],
                    connect_timeout_s=connect_timeout_s,
                )
            except (OSError, http.client.HTTPException) as exc:
                # Connect-phase failure (incl. a connect timeout): retryable —
                # one immediate retry with a fresh resolve+pin.
                last_error = exc
                continue
            try:
                sock.settimeout(read_timeout_s)
                return self._send(target, sock, method, headers, body)
            except TimeoutError:
                # Read-phase timeout: NEVER retried (docstring) — the caller's
                # durable step owns all further retries. Retrying would double
                # the wall time and can blow the caller's Lambda budget before
                # it clears its idempotency record (test-1 root cause), so the
                # read-phase TimeoutError propagates and the transport
                # classifies it as TARGET_TIMEOUT.
                raise
            except (OSError, http.client.HTTPException) as exc:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                last_error = exc
                continue  # one retry, with a fresh resolve+pin
        raise ConnectionError(
            f"connection failed after one retry: {type(last_error).__name__}"
        )

    def _send(
        self,
        target: ParsedTarget,
        sock: ssl.SSLSocket,
        method: str,
        headers: dict[str, str] | None,
        body: bytes | None,
    ) -> HttpResponse:
        conn = _PinnedHTTPSConnection(target.host, sock, timeout=0.0)
        try:
            conn.putrequest(
                method, target.path, skip_host=False, skip_accept_encoding=True
            )
            for key, value in (headers or {}).items():
                conn.putheader(key, value)
            if body is not None and not any(
                key.lower() == "content-length" for key in (headers or {})
            ):
                # http.client does not frame the body on the
                # putrequest/putheader/endheaders path; without an explicit
                # Content-Length API Gateway delivers an empty body and the
                # target rejects the call (dispatch-400 root cause).
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            response = conn.getresponse()
            payload = response.read()
            return HttpResponse(
                status=response.status,
                headers={key.lower(): value for key, value in response.getheaders()},
                body=payload,
            )
        finally:
            conn.close()

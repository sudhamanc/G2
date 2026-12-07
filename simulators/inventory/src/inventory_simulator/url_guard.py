"""The SSRF guard for the admin-configurable callback URL (design §9,
TM-IS-03 — task 7.2).

The CPQ ``url_guard`` pattern (the established precedent): ``callbackUrl`` is
admin-configurable and the simulator POSTs signed payloads to it — the same
SSRF-shaped surface the CPQ simulator's ``targetUrl`` had. Rules
(:func:`validate_callback_url`):

1. the scheme must be ``https``;
2. the host must not be an IP literal in a blocked range;
3. the hostname is resolved (``getaddrinfo``) and **every resolved address**
   must be public — blocked: 127.0.0.0/8, 10.0.0.0/8, 172.16.0.0/12,
   192.168.0.0/16, 169.254.0.0/16 (link-local + metadata 169.254.169.254),
   fc00::/7, ::1, fe80::/10.

**Fail closed:** any resolution failure raises — a hostname that cannot be
resolved is rejected, never passed through. Where it runs: on every config
write (``PUT /_sim/inventory/config``) **and** every callback-send (defense
in depth — DNS can change between the two). Redirects are not followed (the
callback sender disables redirect following). The residual DNS-rebinding
window is bounded by the admin-only surface and the fail-closed ranges (the
CPQ precedent's recorded residual).
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = ["validate_callback_url"]

#: The injectable resolution seam: ``socket.getaddrinfo`` in production, a
#: fake in tests. Returns ``(family, type, proto, canonname, sockaddr)``
#: tuples; only ``sockaddr[0]`` (the IP) is inspected.
Resolver = Callable[[str, int | None], list[tuple[Any, ...]]]


def _is_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True when the address is in a blocked range (design §9)."""
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
    )


def _check_ip_literal(host: str) -> None:
    """Reject an IP literal in a blocked range (fail closed on parse errors)."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return  # not an IP literal — resolved below
    if _is_blocked(ip):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="callbackUrl must not point at a private, loopback, link-local or metadata address",
        )


def validate_callback_url(url: str, *, resolver: Resolver | None = None) -> None:
    """Raise :class:`TmfApiError` (400 ``InvalidInput``) unless *url* is safe.

    ``resolver`` is the injectable seam for tests (each blocked range, a
    public host accepted, a resolution failure rejected); it binds at call
    time so the production default stays ``getaddrinfo``.
    """
    if resolver is None:
        resolver = socket.getaddrinfo
    if not isinstance(url, str) or not url:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="callbackUrl must be a URL",
        )
    try:
        parts = urlsplit(url)
    except ValueError:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="callbackUrl is malformed",
        ) from None
    # 1. https only.
    if parts.scheme != "https":
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="callbackUrl must use https",
        )
    host = parts.hostname
    if not host:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="callbackUrl must carry a host",
        )
    # 2. IP literals in blocked ranges.
    _check_ip_literal(host)
    # 3. every resolved address must be public — fail closed on any failure.
    try:
        infos = resolver(host, parts.port)
    except (socket.gaierror, OSError, ValueError):
        # Fail closed: a resolution failure rejects the URL.
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="callbackUrl host could not be resolved",
        ) from None
    if not infos:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="callbackUrl host could not be resolved",
        )
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]))
        except (ValueError, IndexError):
            # A malformed resolver answer fails closed.
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="callbackUrl host resolution failed validation",
            ) from None
        if _is_blocked(ip):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="callbackUrl must not resolve to a private, loopback, link-local or metadata address",
            )

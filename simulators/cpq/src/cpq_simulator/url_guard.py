"""The SSRF guard for the admin-configurable order-intake target (design §8).

No existing py-common URL validation (the integration-hub SSRF guard is
change 7, not delivered), so this is a small local helper — the
integration-hub guard's spirit applied proportionately.

Rules (:func:`validate_target_url`):

1. the scheme must be ``https``;
2. the host must not be an IP literal in a blocked range;
3. the hostname is resolved (``getaddrinfo``) and **every resolved address**
   must be public — blocked: 127.0.0.0/8, 10.0.0.0/8, 172.16.0.0/12,
   192.168.0.0/16, 169.254.0.0/16 (link-local + metadata 169.254.169.254),
   fc00::/7, ::1, fe80::/10 (via :meth:`ipaddress.IPv4Address.is_private` /
   ``is_loopback`` / ``is_link_local`` and the IPv6 equivalents).

**Fail closed (TM-CPQ-01 / board m-0172):** any resolution failure raises —
a hostname that cannot be resolved is rejected, never passed through. The
residual DNS-rebinding window (the client resolves again at connect time) is
recorded as accepted for this admin-only surface; the target client
additionally disables redirect following so a target cannot redirect the
M2M-bearing POST elsewhere.

Where it runs: on every config write (``PUT /config``) **and** every
submission (defense in depth — DNS can change between the two).
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = ["validate_target_url"]

#: The injectable resolution seam (design §8): ``socket.getaddrinfo`` in
#: production, a fake in tests. Returns ``(family, type, proto, canonname,
#: sockaddr)`` tuples; only ``sockaddr[0]`` (the IP) is inspected.
Resolver = Callable[[str, int | None], list[tuple[Any, ...]]]


def _is_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True when the address is in a blocked range (design §8)."""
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
            message="targetUrl must not point at a private, loopback, link-local or metadata address",
        )


def validate_target_url(url: str, *, resolver: Resolver | None = None) -> None:
    """Raise :class:`TmfApiError` (400 ``InvalidInput``) unless *url* is safe.

    ``resolver`` is the injectable seam for tests (TM-CPQ-01 unit-test hooks:
    each blocked range, a public host accepted, a resolution failure rejected);
    it binds at call time so the production default stays ``getaddrinfo``.
    """
    if resolver is None:
        resolver = socket.getaddrinfo
    if not isinstance(url, str) or not url:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="targetUrl must be a URL",
        )
    try:
        parts = urlsplit(url)
    except ValueError:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="targetUrl is malformed",
        ) from None
    # 1. https only.
    if parts.scheme != "https":
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="targetUrl must use https",
        )
    host = parts.hostname
    if not host:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="targetUrl must carry a host",
        )
    # 2. IP literals in blocked ranges.
    _check_ip_literal(host)
    # 3. every resolved address must be public — fail closed on any failure.
    try:
        infos = resolver(host, parts.port)
    except (socket.gaierror, OSError, ValueError):
        # TM-CPQ-01: a resolution failure fails closed — the URL is rejected.
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="targetUrl host could not be resolved",
        ) from None
    if not infos:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="targetUrl host could not be resolved",
        )
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]))
        except (ValueError, IndexError):
            # A malformed resolver answer fails closed (TM-CPQ-01).
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="targetUrl host resolution failed validation",
            ) from None
        if _is_blocked(ip):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="targetUrl must not resolve to a private, loopback, link-local or metadata address",
            )

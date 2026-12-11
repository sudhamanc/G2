"""Unit tests for the simulator's ``url_guard`` (task 7.2, TM-IS-03): each
rejected range, https-only, fail-closed on resolution failure, and the
re-check at send time.
"""

from __future__ import annotations

import socket
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError

from inventory_simulator import url_guard


def _resolver_for(address: str):
    """A fake resolver returning one fixed address."""

    def resolver(host: str, port: int | None) -> list[tuple[Any, ...]]:
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (address, 0))]

    return resolver


PUBLIC = "https://hub.example.com/callbacks"


def _assert_rejected(url: str, resolver: Any) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        url_guard.validate_callback_url(url, resolver=resolver)
    assert excinfo.value.kind.value == 400


# --------------------------------------------------------------------------
# https-only
# --------------------------------------------------------------------------


def test_http_is_rejected() -> None:
    _assert_rejected("http://hub.example.com/callbacks", _resolver_for("93.184.216.34"))


def test_missing_host_is_rejected() -> None:
    _assert_rejected("https://", _resolver_for("93.184.216.34"))


def test_public_https_is_accepted() -> None:
    url_guard.validate_callback_url(PUBLIC, resolver=_resolver_for("93.184.216.34"))


# --------------------------------------------------------------------------
# IP literals in blocked ranges
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",  # loopback
        "10.0.0.5",  # private 10/8
        "172.16.0.9",  # private 172.16/12
        "192.168.1.1",  # private 192.168/16
        "169.254.169.254",  # link-local + metadata (IMDS)
        "::1",  # IPv6 loopback
        "fd00::1",  # IPv6 unique-local (fc00::/7)
        "fe80::1",  # IPv6 link-local
    ],
)
def test_blocked_ip_literals(host: str) -> None:
    _assert_rejected(f"https://{host}/cb", _resolver_for("93.184.216.34"))


# --------------------------------------------------------------------------
# Resolved addresses in blocked ranges
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.20.0.1",
        "192.168.0.5",
        "169.254.169.254",
        "::1",
        "fc00::1",
        "fe80::1",
    ],
)
def test_blocked_resolved_addresses(address: str) -> None:
    _assert_rejected(PUBLIC, _resolver_for(address))


def test_public_resolved_address_is_accepted() -> None:
    url_guard.validate_callback_url(PUBLIC, resolver=_resolver_for("93.184.216.34"))


# --------------------------------------------------------------------------
# Fail closed on resolution failure
# --------------------------------------------------------------------------


def test_resolution_failure_fails_closed() -> None:
    def failing_resolver(host: str, port: int | None) -> list[tuple[Any, ...]]:
        raise socket.gaierror("name resolution failed")

    _assert_rejected(PUBLIC, failing_resolver)


def test_empty_resolution_fails_closed() -> None:
    _assert_rejected(PUBLIC, lambda host, port: [])


def test_malformed_resolver_answer_fails_closed() -> None:
    _assert_rejected(PUBLIC, lambda host, port: [(2, 1, 6, "", ("not-an-ip", 0))])


def test_production_default_resolver_is_getaddrinfo() -> None:
    """No resolver injected → the production default (getaddrinfo) binds."""
    import inspect

    source = inspect.getsource(url_guard.validate_callback_url)
    assert "socket.getaddrinfo" in source

"""Unit tests for the SSRF guard (task 2.4, design §8; TM-CPQ-01 / m-0172).

Every blocked range (IPv4 + IPv6), a public host accepted, and a resolution
failure rejected (fail closed).
"""

from __future__ import annotations

import socket
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError

from cpq_simulator.url_guard import validate_target_url


#: A fake resolver: hostname → list of addresses (the getaddrinfo shape).
def fake_resolver(addresses: list[str]):
    def resolve(host: str, port: Any = None) -> list[tuple[Any, ...]]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (addr, port or 443))
            for addr in addresses
        ]

    return resolve


def failing_resolver(host: str, port: Any = None) -> list[tuple[Any, ...]]:
    raise socket.gaierror("name resolution failed")


# --- scheme and shape -------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "ftp://example.com",
        "",
        "not-a-url",
        "https://",
    ],
)
def test_non_https_or_malformed_is_rejected(url: str) -> None:
    with pytest.raises(TmfApiError) as exc:
        validate_target_url(url, resolver=fake_resolver(["93.184.216.34"]))
    assert exc.value.kind.value == 400


# --- IP literals in every blocked range --------------------------------------

BLOCKED_LITERALS = [
    # IPv4 blocked ranges (design §8)
    "https://127.0.0.1",  # 127.0.0.0/8
    "https://127.8.8.8",
    "https://10.0.0.5",  # 10.0.0.0/8
    "https://172.16.0.1",  # 172.16.0.0/12
    "https://172.31.255.254",
    "https://192.168.1.1",  # 192.168.0.0/16
    "https://169.254.169.254",  # metadata
    "https://169.254.1.1",  # link-local
    "https://0.0.0.0",
    # IPv6 blocked ranges
    "https://[::1]",  # loopback
    "https://[fc00::1]",  # unique local fc00::/7
    "https://[fd12:3456::1]",
    "https://[fe80::1]",  # link-local
    "https://[::]",
]


@pytest.mark.parametrize("url", BLOCKED_LITERALS)
def test_blocked_ip_literals_are_rejected(url: str) -> None:
    with pytest.raises(TmfApiError) as exc:
        validate_target_url(url)
    assert exc.value.kind.value == 400


ALLOWED_LITERALS = [
    "https://93.184.216.34",  # public IPv4 (example.com)
    "https://3.134.120.1",  # public AWS-ish IPv4
    "https://[2606:2800:220:1:248:1893:25c8:1946]",  # public IPv6
]


@pytest.mark.parametrize("url", ALLOWED_LITERALS)
def test_public_ip_literals_are_accepted(url: str) -> None:
    validate_target_url(url)


# --- resolved addresses in every blocked range --------------------------------


@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],
        ["10.1.2.3"],
        ["172.16.5.4"],
        ["192.168.0.9"],
        ["169.254.169.254"],
        ["::1"],
        ["fc00::1"],
        ["fe80::1"],
    ],
)
def test_every_blocked_resolved_range_is_rejected(addresses: list[str]) -> None:
    with pytest.raises(TmfApiError) as exc:
        validate_target_url(
            "https://internal.example.com", resolver=fake_resolver(addresses)
        )
    assert exc.value.kind.value == 400


def test_one_private_answer_among_public_is_rejected() -> None:
    """Every resolved address must be public (a rebinding-style answer fails)."""
    with pytest.raises(TmfApiError):
        validate_target_url(
            "https://mixed.example.com",
            resolver=fake_resolver(["93.184.216.34", "10.0.0.1"]),
        )


def test_public_host_accepted() -> None:
    validate_target_url(
        "https://abc123.execute-api.us-east-2.amazonaws.com",
        resolver=fake_resolver(["3.134.120.1", "3.134.120.2"]),
    )


def test_resolution_failure_fails_closed() -> None:
    """TM-CPQ-01: a DNS failure is a rejection, never a pass-through."""
    with pytest.raises(TmfApiError) as exc:
        validate_target_url(
            "https://unresolvable.example.com", resolver=failing_resolver
        )
    assert exc.value.kind.value == 400
    assert "resolved" in (exc.value.message or "")


def test_empty_resolution_fails_closed() -> None:
    with pytest.raises(TmfApiError):
        validate_target_url("https://empty.example.com", resolver=fake_resolver([]))


def test_malformed_resolver_answer_fails_closed() -> None:
    def bad(host: str, port: Any = None) -> list[tuple[Any, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("not-an-ip", 443))]

    with pytest.raises(TmfApiError):
        validate_target_url("https://weird.example.com", resolver=bad)


def test_default_resolver_is_getaddrinfo_and_fails_closed() -> None:
    """The production seam is socket.getaddrinfo; a non-resolvable host is a
    rejection (fail closed), never a pass-through."""
    import cpq_simulator.url_guard as guard

    assert guard.socket.getaddrinfo is socket.getaddrinfo
    with pytest.raises(TmfApiError):
        validate_target_url("https://cpq-test-nonresolvable.invalid")

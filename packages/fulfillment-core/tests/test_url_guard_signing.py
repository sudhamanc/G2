"""Task 4.1 — the shared url_guard copy and the HMAC canonical string."""

from __future__ import annotations

import hashlib
import hmac
import socket
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError

from fulfillment_core.signing import canonical_string, sign_callback
from fulfillment_core.url_guard import validate_callback_url

PUBLIC_RESOLVER = lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 0))]


def _resolver_for(ip: str):
    def resolver(host: str, port: int | None) -> list[tuple[Any, ...]]:
        return [(2, 1, 6, "", (ip, 0))]

    return resolver


BLOCKED_LITERALS = [
    "127.0.0.1",
    "10.0.0.5",
    "172.16.0.1",
    "192.168.1.1",
    "169.254.169.254",
    "::1",
    "fc00::1",
    "fe80::1",
    "::ffff:10.0.0.1",  # IPv4-mapped — is_private catches it
]


@pytest.mark.parametrize("literal", BLOCKED_LITERALS)
def test_blocked_ip_literals(literal: str) -> None:
    with pytest.raises(TmfApiError):
        validate_callback_url(f"https://{literal}/callbacks/cosmos")


@pytest.mark.parametrize(
    "ip",
    ["127.0.0.1", "10.1.2.3", "172.16.5.4", "192.168.0.9", "169.254.169.254", "::1"],
)
def test_blocked_resolved_addresses(ip: str) -> None:
    with pytest.raises(TmfApiError):
        validate_callback_url(
            "https://hub.example.com/callbacks/cosmos", resolver=_resolver_for(ip)
        )


def test_public_host_accepted() -> None:
    validate_callback_url(
        "https://hub.example.com/callbacks/cosmos", resolver=PUBLIC_RESOLVER
    )


def test_resolution_failure_fails_closed() -> None:
    def failing(host: str, port: int | None) -> list[tuple[Any, ...]]:
        raise socket.gaierror("nodename nor servname provided")

    with pytest.raises(TmfApiError):
        validate_callback_url("https://nope.example.com/x", resolver=failing)


def test_non_https_rejected() -> None:
    with pytest.raises(TmfApiError):
        validate_callback_url("http://hub.example.com/x", resolver=PUBLIC_RESOLVER)


def test_no_redirects_the_sender_disables_them() -> None:
    # The guard itself does not follow redirects; the sender's _NoRedirect
    # handler is asserted in the callback tests. Here: a 3xx answer surfaces
    # as an error (the delivered pattern).
    from fulfillment_core.callback import _NoRedirect

    handler = _NoRedirect()
    assert (
        handler.redirect_request(None, None, 302, "found", None, "https://elsewhere")
        is None
    )


# -- signing ---------------------------------------------------------------------


def test_canonical_string_shape() -> None:
    assert canonical_string("1734177600", '{"a":1}') == '1734177600.{"a":1}'


def test_signature_recomputed_against_the_hub_convention() -> None:
    # The hub receiver's delivered canonical string: HMAC-SHA256 over
    # "<epochSeconds>.<raw body>" (m-1074 — epoch, never ISO).
    body = '{"workOrderId":"wo-abc","status":"completed"}'
    secret = "test-hmac-secret"
    timestamp, signature = sign_callback(
        body=body, secret=secret, timestamp="1734177600"
    )
    expected = hmac.new(
        secret.encode(), f"1734177600.{body}".encode(), hashlib.sha256
    ).hexdigest()
    assert timestamp == "1734177600"
    assert signature == expected
    # The timestamp parses as int() — the receiver's contract.
    assert int(timestamp) == 1734177600


def test_sign_callback_defaults_to_epoch_seconds() -> None:
    timestamp, _ = sign_callback(body="{}", secret="s")
    assert timestamp.isdigit()  # a decimal-integer string — never ISO
